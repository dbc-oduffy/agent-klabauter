"""Resumable-landing queue: a finished run whose land_run hit a deadline waits here to be landed again.

One entry per run_id under `<queue_dir>`, states by rename (the `ask_spool.record` shape):
`<run_id>.json` pending -> `<run_id>.claimed` -> `<run_id>.done`. Files are 0600 and written
tmp + `os.replace`, so a reader never sees a partial entry. The directory is the warm runtime dir of
the engine clone (`breadcrumb.svc_dir`), never a path inside a repo.

Invariants: a run_id has at most one live entry; a second `enqueue` bumps `attempts` and `last_leg`
on it and never resets `enqueued_at`. An enqueue that lands while the entry is claimed (the resume
attempt itself hit a deadline) marks it `requeued`, and `finish` then returns it to pending instead
of closing it. A finished run is never re-queued. Every state change appends one line to
`<queue_dir>/land-resume.log`; logging failures are swallowed.
"""

from __future__ import annotations

import json
import os
import secrets
import time
from pathlib import Path
from typing import Optional

from coordinator_core.ask_spool import record
from coordinator_core.ops.dispatch_emit.automatic_recovery_hold import automatic_recovery_held, repo_root_is_checkout

QUEUE_DIRNAME = "land-resume"
LOG_FILENAME = "land-resume.log"
PENDING_SUFFIX = ".json"
CLAIMED_SUFFIX = ".claimed"
DONE_SUFFIX = ".done"
TMP_SUFFIX = ".tmp"

#: Bumps past this many attempts wait `BACKOFF_BASE_SECS * 2**(extra)` (capped) before the next try; no count retires an entry.
BACKOFF_FREE_ATTEMPTS = 2
BACKOFF_BASE_SECS = 15.0
BACKOFF_MAX_SECS = 900.0
#: Minimum seconds between two `held` log notices for one entry.
NOTICE_PERIOD_SECS = 900.0
#: A claim older than this whose claimer pid is provably dead is returned to pending.
CLAIM_STALE_SECS = 300.0

OUTCOME_LANDED = "landed"
OUTCOME_EXPIRED = "expired"
OUTCOME_HANDED_OFF = "handed_off"
PARKED_NOTE = "repo-root-missing"
PARKED_HELD_NOTE = "automatic-recovery-held"
PARKED_INVALID_NOTE = "repo-root-invalid"
#: `next_action.kind` of the land call an expired green entry leaves on its run's halt marker.
HANDOFF_KIND = "land"

FILE_MODE = 0o600
DIR_MODE = 0o700


def queue_dir(root: Optional[Path] = None) -> Path:
    """The queue directory of the engine clone `root` (default: this module's clone)."""
    from coordinator_core.warm import breadcrumb

    return breadcrumb.svc_dir(root) / QUEUE_DIRNAME


def _safe(run_id: object) -> bool:
    return isinstance(run_id, str) and bool(run_id) and not any(c in run_id for c in "/\\") and run_id not in (".", "..")


def _path(root: Optional[Path], run_id: str, suffix: str) -> Path:
    return queue_dir(root) / (run_id + suffix)


def _log(root: Optional[Path], run_id: str, state: str, entry: Optional[dict] = None, note: str = "") -> None:
    try:
        stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        tail = ""
        if entry:
            tail = f" attempts={entry.get('attempts')} leg={entry.get('last_leg')}"
        line = f"{stamp} run={run_id} state={state}{tail}{(' ' + note) if note else ''}\n"
        with open(queue_dir(root) / LOG_FILENAME, "a", encoding="utf-8", newline="\n") as fh:
            fh.write(line)
    except Exception:
        pass


def _write(path: Path, entry: dict) -> None:
    """Atomic 0600 write of `entry` at `path`."""
    path.parent.mkdir(mode=DIR_MODE, parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.{os.getpid()}-{secrets.token_hex(4)}{TMP_SUFFIX}")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, FILE_MODE)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            json.dump(entry, fh, separators=(",", ":"))
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def read_entry(path: object) -> Optional[dict]:
    """The entry at `path`, or None when it is absent or malformed."""
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) and _safe(data.get("run_id")) else None


def load(root: Optional[Path], run_id: str) -> Optional[dict]:
    """The live (pending or claimed) entry for `run_id`, or None."""
    if not _safe(run_id):
        return None
    for suffix in (PENDING_SUFFIX, CLAIMED_SUFFIX):
        entry = read_entry(_path(root, run_id, suffix))
        if entry is not None:
            return entry
    return None


def _fold_into_claim(root: Optional[Path], run_id: str, pending: Path, bumped: dict) -> None:
    """Undo a pending bump that raced a claim: the drainer renamed the entry to `.claimed` between
    the bump's read and write, so the write recreated a second live entry. Drop it and carry the
    bump onto the claim (marked `requeued`)."""
    claimed_path = _path(root, run_id, CLAIMED_SUFFIX)
    claimed = read_entry(claimed_path)
    if claimed is None:
        return
    try:
        os.unlink(pending)
    except OSError:
        return
    claimed["attempts"] = max(int(claimed.get("attempts", 0)), int(bumped.get("attempts", 0)))
    claimed["last_leg"] = bumped.get("last_leg")
    _merge_legs(claimed, bumped.get("completed_legs"))
    claimed["requeued"] = True
    _write(claimed_path, claimed)


def _merge_legs(entry: dict, legs: object) -> None:
    """Merge the `completed_legs` mapping `legs` into `entry`; a non-mapping or empty `legs` changes nothing."""
    if isinstance(legs, dict) and legs:
        merged = entry.get("completed_legs")
        merged = dict(merged) if isinstance(merged, dict) else {}
        merged.update(legs)
        entry["completed_legs"] = merged


def enqueue(
    root: Optional[Path], run_id: str, params: dict, leg: Optional[str], delay_secs: float = 0.0,
    completed_legs: Optional[dict] = None,
) -> bool:
    """Queue `run_id` for a later landing; True when a live entry now exists for it.

    A second call for a live run_id bumps `attempts` and sets `last_leg` on that entry. A positive
    `delay_secs` is a wait on a running child, not a failed attempt: it sets `not_before` (`next_due`
    skips the entry until then) and leaves `attempts` unbumped. A failed-attempt bump past
    `BACKOFF_FREE_ATTEMPTS` sets `not_before` by exponential backoff and logs a `held` notice once per
    `NOTICE_PERIOD_SECS`; an entry is never retired by attempt count or age. False
    when the run already finished, `run_id` is unsafe, or the queue could not be written. The caller
    reads `load` + `expired` afterwards.

    `completed_legs` (leg name -> JSON-able record of a finished leg's result) is persisted on the
    entry; a bump merges it over what the entry holds, so a resumed land can start at the parked leg."""
    if not _safe(run_id):
        return False
    try:
        if _path(root, run_id, DONE_SUFFIX).exists():
            return False
        now = time.time()
        for suffix in (PENDING_SUFFIX, CLAIMED_SUFFIX):
            path = _path(root, run_id, suffix)
            entry = read_entry(path)
            if entry is None:
                continue
            if delay_secs > 0:
                entry["not_before"] = now + delay_secs
            else:
                entry["attempts"] = int(entry.get("attempts", 0)) + 1
                entry.pop("not_before", None)
                extra = entry["attempts"] - BACKOFF_FREE_ATTEMPTS
                if extra > 0:
                    entry["not_before"] = now + min(BACKOFF_BASE_SECS * (2.0 ** min(extra - 1, 20)), BACKOFF_MAX_SECS)
                    if now - float(entry.get("last_notice_at", 0.0)) >= NOTICE_PERIOD_SECS:
                        entry["last_notice_at"] = now
                        _log(root, run_id, "held", entry, "backoff-until=%d" % int(entry["not_before"]))
            entry["last_leg"] = leg
            _merge_legs(entry, completed_legs)
            if suffix == CLAIMED_SUFFIX:
                entry["requeued"] = True
            _write(path, entry)
            if suffix == PENDING_SUFFIX:
                _fold_into_claim(root, run_id, path, entry)
            _log(root, run_id, "bumped", entry)
            return True
        entry = {
            "run_id": run_id,
            "repo_root": str(params.get("root") or params.get("repo_root") or "") if isinstance(params, dict) else "",
            "params": params,
            "enqueued_at": now,
            "attempts": 1,
            "last_leg": leg,
        }
        _merge_legs(entry, completed_legs)
        if delay_secs > 0:
            entry["not_before"] = now + delay_secs
        _write(_path(root, run_id, PENDING_SUFFIX), entry)
        _log(root, run_id, "enqueued", entry)
        return True
    except Exception:
        return False


def expired(entry: dict, now: float) -> bool:
    """True only when `entry` is unreadable (non-numeric `attempts` or `enqueued_at`).

    Neither attempt count nor age retires an entry."""
    try:
        int(entry.get("attempts", 0))
        float(entry.get("enqueued_at", now))
        return False
    except (TypeError, ValueError):
        return True


def _waiting(entry: dict, now: float) -> bool:
    """True when `entry` carries a `not_before` still in the future."""
    try:
        return float(entry.get("not_before", 0.0)) > now
    except (TypeError, ValueError):
        return False


def _reclaim_stale(root: Optional[Path], directory: Path, now: float) -> None:
    """Return a dead claimer's `.claimed` entry to pending (stale mtime and provably dead pid)."""
    for name in os.listdir(directory):
        if not name.endswith(CLAIMED_SUFFIX):
            continue
        path = directory / name
        try:
            if now - os.stat(path).st_mtime <= CLAIM_STALE_SECS:
                continue
        except OSError:
            continue
        entry = read_entry(path)
        pid = entry.get("claimed_by") if entry else None
        if entry is not None and isinstance(pid, int) and record.pid_state(pid) is not False:
            continue
        run_id = name[: -len(CLAIMED_SUFFIX)]
        try:
            os.rename(path, directory / (run_id + PENDING_SUFFIX))
        except OSError:
            continue
        _log(root, run_id, "reclaimed", entry)


def parked_reason(entry: dict, cache: Optional[dict] = None) -> Optional[str]:
    """Why `entry` must not resume now, or None. `held` is a hold marker on its root or its run's `held.json`; `PARKED_NOTE` a root that is
    not a git checkout; `PARKED_INVALID_NOTE` a relative root. An empty root is None: the run id resolves it.
    `cache` memoizes one answer per distinct root so a scan stats each root once."""
    recorded = entry.get("repo_root")
    if not isinstance(recorded, str) or not recorded:
        return None
    if cache is not None and recorded in cache:
        return cache[recorded] or _run_held(recorded, entry)
    if not os.path.isabs(recorded):
        reason: Optional[str] = PARKED_INVALID_NOTE
    elif automatic_recovery_held(recorded):
        reason = PARKED_HELD_NOTE
    elif not repo_root_is_checkout(recorded):
        reason = PARKED_NOTE
    else:
        reason = None
    if cache is not None:
        cache[recorded] = reason
    return reason or _run_held(recorded, entry)


def _run_held(recorded: str, entry: dict) -> Optional[str]:
    """`PARKED_HELD_NOTE` when the entry's run is on hold in `recorded`, or its hold cannot be read."""
    from coordinator_core.ops.dispatch_emit import auto_resume_gate

    run_id = entry.get("run_id")
    return PARKED_HELD_NOTE if isinstance(run_id, str) and run_id and auto_resume_gate.held(Path(recorded), run_id) else None


def _park_in_place(root: Optional[Path], run_id: str, src: Path, reason: str, now: float) -> None:
    """Leave a parked entry pending and unresumed, logging `reason` once per `NOTICE_PERIOD_SECS`; it is claimable
    again once the root returns. The notice rewrite runs under a claim so a concurrent bump is never overwritten,
    and a failure is logged. Creates no directory under the root."""
    dst = src.with_name(src.name[: -len(PENDING_SUFFIX)] + CLAIMED_SUFFIX)
    try:
        os.rename(src, dst)
    except OSError:
        return
    try:
        current = read_entry(dst)
        if current is not None and now - float(current.get("last_notice_at", 0.0)) >= NOTICE_PERIOD_SECS:
            current["last_notice_at"] = now
            current.pop("requeued", None)
            current.pop("claimed_by", None)
            _write(dst, current)
            _log(root, run_id, "held", current, reason)
    except Exception as exc:  # noqa: BLE001 -- the entry is returned to pending below either way
        _log(root, run_id, "held", None, "%s notice-failed=%s" % (reason, type(exc).__name__))
    finally:
        try:
            os.replace(dst, src)
        except OSError as exc:
            _log(root, run_id, "held", None, "%s release-failed=%s" % (reason, type(exc).__name__))


#: queue directory -> its mtime_ns when a scan found it empty; an unchanged mtime means still empty.
_EMPTY_SCANNED: dict = {}
#: An empty scan is cached only once the directory mtime is this old, so a same-tick add is never missed.
_EMPTY_SETTLE_SECS = 2.0


def next_due(root: Optional[Path], now: float) -> Optional[Path]:
    """Claim the oldest pending entry and return its claimed path; None when none is due.

    An entry whose `repo_root` is held, relative or not a git checkout is parked: it stays pending, is never
    expired or resumed while parked, and its aging resumes when the root returns.

    An expired entry is finished as `expired` (or `handed_off`, see `_hand_off_green`) and skipped.
    The empty-queue cost is one failed `listdir`. A claim is a rename, so only one drainer wins an entry."""
    directory = queue_dir(root)
    try:
        mtime_ns = os.stat(directory).st_mtime_ns
    except OSError:
        return None
    if _EMPTY_SCANNED.get(directory) == mtime_ns:
        return None
    try:
        _reclaim_stale(root, directory, now)
        listing = os.listdir(directory)
        names = sorted(n for n in listing if n.endswith(PENDING_SUFFIX))
    except OSError:
        return None
    if not listing and now - mtime_ns / 1e9 > _EMPTY_SETTLE_SECS:
        _EMPTY_SCANNED[directory] = mtime_ns
    roots: dict = {}
    for name in names:
        run_id = name[: -len(PENDING_SUFFIX)]
        src = directory / name
        dst = directory / (run_id + CLAIMED_SUFFIX)
        entry = read_entry(src)
        if entry is None:
            continue
        parked = parked_reason(entry, roots)
        if parked is not None:
            if parked != PARKED_HELD_NOTE:
                _park_in_place(root, run_id, src, parked, now)
            continue
        if expired(entry, now):
            try:
                os.rename(src, dst)
            except OSError:
                continue
            entry["claimed_by"] = os.getpid()
            outcome, note = _hand_off_green(run_id, entry)
            _finish_claimed(root, run_id, dst, entry, outcome, note)
            continue
        if _waiting(entry, now):
            continue
        try:
            os.rename(src, dst)
        except OSError:
            continue
        entry["claimed_by"] = os.getpid()
        entry["claimed_at"] = now
        try:
            _write(dst, entry)
        except OSError:
            pass
        _log(root, run_id, "claimed", entry)
        return dst
    return None


def _land_call(entry: dict) -> str:
    """The one `dispatch.land_run` call that resumes the entry's run: its run id, mode and root."""
    raw = entry.get("params")
    params: dict = raw if isinstance(raw, dict) else {}
    args = {"run_id": entry["run_id"]}
    for key in ("mode", "root"):
        if isinstance(params.get(key), str) and params[key]:
            args[key] = params[key]
    return "coordinator-invoke dispatch.land_run '" + json.dumps(args, separators=(",", ":")) + "'"


def _hand_off_green(run_id: str, entry: dict) -> tuple:
    """`(outcome, log note)` for an expired entry: `handed_off` after stamping the run's halt marker
    with one land-call `next_action` when the run's own records are green, else `expired`.

    No hand-off is invented without the run's records: an empty `repo_root`, a missing run dir, an
    unreadable or non-halted marker, a red or signal-less run, or a failed write all stay `expired`.
    Pure file reads and one atomic write; no git."""
    repo_root = entry.get("repo_root")
    if not isinstance(repo_root, str) or not repo_root:
        return OUTCOME_EXPIRED, "handoff=skipped:no-repo-root"
    try:
        from coordinator_core.atomic_replace import atomic_write_bytes
        from coordinator_core.ops.dispatch_emit.halt_strand_census import WITHHELD_PRINTS_FILE, _green
        from coordinator_core.ops.dispatch_emit.halted_run import HALTED_FILE
        from coordinator_core.session import record_homes

        run_dir = Path(record_homes.home_dir(str(repo_root), "warp")) / run_id
        if not run_dir.is_dir():
            return OUTCOME_EXPIRED, "handoff=skipped:no-run-dir"
        marker_path = run_dir / HALTED_FILE
        try:
            marker = json.loads(marker_path.read_bytes().decode("utf-8"))
        except (OSError, ValueError):
            marker = None
        if not isinstance(marker, dict) or marker.get("status", "halted") != "halted":
            return OUTCOME_EXPIRED, "handoff=skipped:marker-unreadable"
        green, _signals = _green(run_dir)
        if not green:
            return OUTCOME_EXPIRED, "handoff=skipped:not-green"
        arts = marker.get("run_artifacts")
        withheld = arts.get("withheld") if isinstance(arts, dict) else None
        if not isinstance(withheld, dict) or not withheld:
            try:
                withheld = json.loads((run_dir / WITHHELD_PRINTS_FILE).read_bytes().decode("utf-8"))
            except (OSError, ValueError):
                withheld = {}
        paths = sorted(p for p in withheld if isinstance(p, str)) if isinstance(withheld, dict) else []
        marker["next_action"] = {
            "kind": HANDOFF_KIND,
            "op": "dispatch.land_run",
            "call": _land_call(entry),
            "run_id": run_id,
            "last_leg": entry.get("last_leg"),
            "withheld_paths": paths,
        }
        atomic_write_bytes(marker_path, json.dumps(marker, indent=2).encode("utf-8"))
    except Exception as exc:  # noqa: BLE001 -- the drain path never raises; today's `expired` stands
        return OUTCOME_EXPIRED, f"handoff=failed:{type(exc).__name__}"
    return OUTCOME_HANDED_OFF, f"handoff=land-call paths={len(paths)}"


def _finish_claimed(
    root: Optional[Path], run_id: str, claimed: Path, entry: dict, outcome: str, note: str = "",
) -> None:
    tail = f"outcome={outcome}" + (f" {note}" if note else "")
    if entry.get("requeued") and outcome not in (OUTCOME_EXPIRED, OUTCOME_HANDED_OFF):
        entry.pop("requeued", None)
        entry.pop("claimed_by", None)
        _write(claimed, entry)
        os.replace(claimed, claimed.with_name(run_id + PENDING_SUFFIX))
        _log(root, run_id, "requeued", entry, tail)
        return
    entry["outcome"] = outcome
    entry["finished_at"] = time.time()
    _write(claimed, entry)
    os.replace(claimed, claimed.with_name(run_id + DONE_SUFFIX))
    _log(root, run_id, "finished", entry, tail)


def finish(root: Optional[Path], run_id: str, outcome: str) -> bool:
    """Close the claimed entry for `run_id` with `outcome`; True when it changed state.

    `outcome` is `landed`, `expired` or `handed_off`. An entry re-enqueued during its own claim goes
    back to pending instead (unless `outcome` is `expired` or `handed_off`)."""
    if not _safe(run_id):
        return False
    claimed = _path(root, run_id, CLAIMED_SUFFIX)
    entry = read_entry(claimed)
    if entry is None:
        return False
    try:
        _finish_claimed(root, run_id, claimed, entry, outcome)
    except OSError:
        return False
    return True
