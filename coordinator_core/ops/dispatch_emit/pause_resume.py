"""coordinator_core.ops.dispatch_emit.pause_resume -- which open pauses have a cleared cause the engine may resume.

`cause_cleared(root, pause)` answers one pause with one bounded marker read (plus one test-leg read for
`retest-green`) and an in-process HEAD read; `auto_resume(root, now)` returns the run ids of the open pauses
whose cause is cleared. The launch is the caller's (`unlanded_ask.tick` spools each id uncharged).

Negative-spec:
  - Never launches, never writes: `halt_pauses.resume_paused` only composes a script, and this module calls neither.
  - A pause kind with no `halt_remedy_class.CAUSE_CLEARED` predicate, an unreadable marker, or a predicate that
    cannot decide is NOT cleared: it stays surfaced.
"""

from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional

from coordinator_core.atomic_replace import atomic_write_bytes
from coordinator_core.git import git_state
from coordinator_core.ops.dispatch_emit import halt_pauses, halted_run
from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
from coordinator_core.ops.dispatch_emit.halt_remedy_class import CAUSE_CLEARED, review_blocked_kind
from coordinator_core.ops.dispatch_emit.unlanded_ask_ledger import STATE_DIR

TEST_LEG_FILE = "test-leg.json"


def _marker(root: Path, pause: halt_pauses.Pause) -> Optional[dict]:
    try:
        return halted_run.read_strict(record_dir(root, pause.run_id))
    except ValueError:
        return None


def _head_moved(root: Path, pause: halt_pauses.Pause, marker: dict, now: float) -> bool:
    """HEAD differs from the run's earliest recorded base (`run_base_sha`), not from HEAD at halt time: any
    commit since the run began, the run's own included, counts as moved."""
    base = marker.get(halted_run.HALT_RUN_BASE_FIELD)
    head = git_state.head_sha(root)
    return isinstance(base, str) and bool(base) and head is not None and head != base


def _co_tenant_gone(root: Path, pause: halt_pauses.Pause, marker: dict, now: float) -> bool:
    """A peer's uncommitted edit blocks the run until it commits: the refused paths are named and HEAD moved."""
    return bool(marker.get(halted_run.HALT_REFUSED_PATHS_FIELD)) and _head_moved(root, pause, marker, now)


RETEST_BACKOFF_SECONDS: int = 900

#: Per-repo stamp of the first sweep that could restart test halts and dead runs by itself. An older halt stays held.
RETEST_SINCE_FILE = f"{STATE_DIR}/retest-since.json"


def stamp_retest_since(root: Path, now: float) -> None:
    """Record `now` as the restart cut-off of the repo at `root`, once; an existing stamp is never moved."""
    path = Path(root) / RETEST_SINCE_FILE
    if path.exists():
        return
    try:
        atomic_write_bytes(path, json.dumps({"since": now}).encode("utf-8"), preserve_mode=False)
    except OSError:
        return  # no stamp: no halt of this repo restarts on time or on a moved HEAD; the next sweep retries


def _epoch(stamp: object) -> Optional[float]:
    if not isinstance(stamp, str):
        return None
    try:
        moment = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError:
        return None
    return (moment.replace(tzinfo=timezone.utc) if moment.tzinfo is None else moment).timestamp()


def halted_since_cutoff(root: Path, marker: dict) -> bool:
    """True for a halt recorded at or after the repo's cut-off. False with no stamp or no readable `halted_at`, so an
    engine upgrade never restarts a repo's old halts in a wave."""
    return _since_cutoff(root, marker.get(halted_run.HALTED_AT_FIELD))


def died_since_cutoff(root: Path, marker: dict) -> bool:
    """`halted_since_cutoff` for a run the engine found dead: judged on its last own sign of life, never on the time
    somebody found it. False when the marker records none."""
    return _since_cutoff(root, marker.get(halted_run.LAST_SIGNAL_FIELD))


def _since_cutoff(root: Path, stamp: object) -> bool:
    at = _epoch(stamp)
    if at is None:
        return False
    try:
        since = json.loads((Path(root) / RETEST_SINCE_FILE).read_text(encoding="utf-8")).get("since")
    except (OSError, ValueError, AttributeError):
        return False
    return not isinstance(since, bool) and isinstance(since, (int, float)) and at >= since


def retest_due(root: Path, marker: dict, now: float) -> bool:
    """True when a test halt recorded at or after the repo's cut-off may restart: HEAD moved past the run's base, or
    `RETEST_BACKOFF_SECONDS` passed since the halt. No test ran; the restarted run runs them, and the caller's
    cooldown and same-halt cap bound the restarts. False with no stamp, or for a marker with no `halted_at`."""
    if not halted_since_cutoff(root, marker):
        return False
    if now - _epoch(marker[halted_run.HALTED_AT_FIELD]) >= RETEST_BACKOFF_SECONDS:
        return True
    base, head = marker.get(halted_run.HALT_RUN_BASE_FIELD), git_state.head_sha(Path(root))
    return isinstance(base, str) and bool(base) and bool(head) and head != base


def _halted_epoch(pause: halt_pauses.Pause) -> Optional[float]:
    try:
        stamp = datetime.fromisoformat(pause.halted_at.replace("Z", "+00:00"))
        return (stamp.replace(tzinfo=timezone.utc) if stamp.tzinfo is None else stamp).timestamp()
    except (ValueError, AttributeError):
        return None


def _retest_green(root: Path, pause: halt_pauses.Pause, marker: dict, now: float) -> bool:
    """Clears on a green test leg at HEAD, on HEAD past the run's base, or `RETEST_BACKOFF_SECONDS` after the pause.

    Only the first arm is a retest: the other two clear with no test run, so the resume they trigger is bounded by
    the caller's cooldown and re-halt guard, never by this predicate."""
    if _head_moved(root, pause, marker, now):
        return True
    halted = _halted_epoch(pause)
    if halted is not None and now - halted >= RETEST_BACKOFF_SECONDS:
        return True
    try:
        leg = json.loads((record_dir(root, pause.run_id) / TEST_LEG_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    if not isinstance(leg, dict):
        return False
    green = leg.get("status") in ("pass", "pass-with-skips") and leg.get("tests_failed") == 0 and (leg.get("tests_run") or 0) > 0
    head = git_state.head_sha(root)
    return bool(green and head is not None and leg.get("head_sha") == head)


def _usage_window_reset(root: Path, pause: halt_pauses.Pause, marker: dict, now: float) -> bool:
    """`usage_limit` records `<agent label> <resets_at_iso>`: cleared once `now` is past that instant."""
    reason = marker.get(halted_run.HALT_REASON_FIELD)
    stamp = reason.split()[-1] if isinstance(reason, str) and reason.split() else ""
    try:
        moment = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    except ValueError:
        return False
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return now >= moment.timestamp()


def _human_answer_recorded(root: Path, pause: halt_pauses.Pause, marker: dict, now: float) -> bool:
    """A revise note was stamped on the halt and no resume has consumed it."""
    revised = marker.get(halted_run.REVISED_AT_FIELD)
    return isinstance(revised, str) and bool(revised) and marker.get(halted_run.REVISED_CONSUMED_FIELD) != revised


def _run_repo_root(root: Path, pause: halt_pauses.Pause, marker: dict) -> Optional[Path]:
    """The repo the halted run executed in: the `repo_root` of the workflow-fire receipt bound to the marker's
    `fire_id` and this run id, read from the engine root's registry. None when the marker names no fire, the
    receipt is absent, unreadable or bound to another run."""
    from coordinator_core.ops.workflow_fire import fire

    fire_id = marker.get(halted_run.HALT_FIRE_FIELD)
    if not (isinstance(fire_id, str) and halt_pauses._FIRE_ID.fullmatch(fire_id)):
        return None
    try:
        row = json.loads(fire._record_path(fire._registry_dir(str(root)), fire_id).read_text(encoding="utf-8"))
    except (OSError, RuntimeError, ValueError):
        return None
    repo = row.get("repo_root") if isinstance(row, dict) else None
    if not (isinstance(repo, str) and repo) or row.get("run_id") != pause.run_id or row.get("fire_id") != fire_id:
        return None
    return Path(repo)


def _mirror_slot_free(root: Path, pause: halt_pauses.Pause, marker: dict, now: float) -> bool:
    """A legacy `mirror_busy` pause clears once the halted run's own repo resolves: verification runs in the
    working tree, so no slot is held. A repo that cannot be resolved from the marker is not cleared."""
    return _run_repo_root(root, pause, marker) is not None


_PREDICATES: dict[str, Callable[[Path, halt_pauses.Pause, dict, float], bool]] = {
    "mirror-slot-free": _mirror_slot_free,
    "head-moved": _head_moved,
    "co-tenant-gone": _co_tenant_gone,
    "retest-green": _retest_green,
    "usage-window-reset": _usage_window_reset,
    "human-answer-recorded": _human_answer_recorded,
}


def remedy_kind(pause: halt_pauses.Pause, marker: Optional[dict]) -> str:
    """The `HALT_REMEDY` key of `pause`: its halt kind, a `review_blocked` marker blocked only by failing
    tests resolving to `review_blocked-failing_test`."""
    return review_blocked_kind(marker) if marker and pause.halt_kind == "review_blocked" else pause.halt_kind


def cause_cleared(root: Path, pause: halt_pauses.Pause, now: Optional[float] = None) -> bool:
    """True when `pause`'s recorded cause has gone; False for a kind with no predicate, an unreadable marker,
    or a marker that is no longer `halted`."""
    base = Path(root)
    marker = _marker(base, pause)
    if marker is None or marker.get("status") != halted_run.STATUS_HALTED:
        return False
    name = CAUSE_CLEARED.get(remedy_kind(pause, marker))
    predicate = _PREDICATES.get(name) if name else None
    if predicate is None:
        return False
    return bool(predicate(base, pause, marker, time.time() if now is None else now))


def wait_released(root: Path, waiter_id: str, writes: object) -> bool:
    """True when a stage-wait on a halted or dead holder no longer needs to hold: `writes` (the waiter's paths) is
    non-empty and no live peer run holds any of them uncommitted. A halted holder holds nothing, so the waiter's
    disjoint hunks may land; a path with a live owner, or an owner lookup that fails, keeps the wait."""
    from coordinator_core.ops.dispatch_emit import co_tenant_owner

    paths = [w for w in writes if isinstance(w, str) and w] if isinstance(writes, (list, tuple, set, frozenset)) else []
    if not paths:
        return False
    try:
        return all(co_tenant_owner.owner_of(Path(root), p, exclude_run_id=waiter_id).get("run_id") is None for p in paths)
    except Exception:  # noqa: BLE001 -- an undecidable lookup keeps the wait
        return False


def auto_resume(root: Path, now: float) -> list[str]:
    """Run ids of the open pauses under `root` whose cause is cleared at `now` (epoch seconds), oldest first."""
    base = Path(root)
    return [p.run_id for p in halt_pauses.open_pauses(base) if cause_cleared(base, p, now)]
