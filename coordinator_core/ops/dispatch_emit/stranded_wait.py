"""Idle-tick sweep that ends every un-started stage wait: each typed blocker is evaluated by `blocker_check`.

`stage_wait.wake_on_end` fires only from `run_token.consume`/`discard`; a blocker that halts does neither, so
its waiter's record stays `started: false`. The warm idle tick calls `on_idle_tick`; per un-started record:

- every blocker cleared: the record starts and `run_token._resume_stage_waiter` runs its `resume_action`
  (`refire`, `close_landed` at the landed-marker sha, `notify`), stamped `resumed_by: engine`, `session: null`;
  a spooled refire has started nothing and is stamped `woken_at` instead.
- a halted owner with a verified cleared dependency: shared recovery admission queues its successor.
- a dead blocker or a halt undriven past `UNDRIVEN_HALT_AGE_S` with no refire spooled:
  `on_blocker_dead: surface` holds the park (`status: attention`, never `proceeded_without`) and tells the waiter's
  repo EM through one bridge message (the waiter's own session, else a live session of the repo); no PM flag is
  written. Deleting the engine-owned `<waiter>.hold` marker proceeds without the blocker, attributed to the PM; the
  blocker turning cleared ends the hold on its own. `proceed` drops a dead blocker with no recovery sizing.
- a halted owner whose work is landed (`unlanded_ask.landed_work`) is not refired: its blocker is dropped as cleared,
  or a `close_landed` waiter is held for the PM.

A wait judged quiet (no action, no write, nothing deferred) keeps the signatures of every file its judgement opened or
listed; while they and its record are unchanged and `REVALIDATE_S` has not passed, the idle watch skips the repo.

Stat/json reads only; no git, no spawn, no sleep. Only a `close_landed` resume spawns, and only on that event.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import re
import sys
import threading
import time
from pathlib import Path
from typing import Callable, Iterable, Iterator, Optional

from coordinator_core.atomic_replace import atomic_write_bytes
from coordinator_core.ops.dispatch_emit import blocker_check, pending_oracle, run_token, stage_wait
from coordinator_core.ops.dispatch_emit.automatic_recovery_hold import automatic_recovery_held
from coordinator_core.warm import idle_watch, recovery_roots

# First-tick preload: loaded at import so the first idle tick pays no lazy-import cost.
from coordinator_core.ask_spool import drain as _ask_spool_drain, record as _ask_spool_record  # noqa: F401
from coordinator_core.git import git_state as _git_state  # noqa: F401
from coordinator_core.ops.dispatch_emit import ask_contract, halt_pauses, halted_run, pause_resume, unlanded_ask  # noqa: F401
from coordinator_core.ops.dispatch_emit import halt_remedy_class as _halt_remedy_class  # noqa: F401
from coordinator_core.warm import live_runs as _live_runs  # noqa: F401

SOURCE = "stranded-wait"

#: Interval used by unlanded-ask reconciliation.
REFIRE_COOLDOWN_S = 900.0

STATUS_ATTENTION = "attention"

#: Seconds a halt may sit undriven before its waiter's repo EM is told even when no refire is spooled.
UNDRIVEN_HALT_AGE_S = blocker_check.UNDRIVEN_HALT_AGE_S

HOLD_SUFFIX = ".hold"

ROSTER_FILE = "unlanded-repos.json"

#: First element of the idle-watch key of one repo's wait sweep.
_GATE_KEY = "stranded-wait"
_UNLANDED_GATE_KEY = "unlanded-ask"

# invariant: an attention park never expires; `stage_wait.expired` reads this deadline.
_ATTENTION_DEADLINE_S = 10 * 365 * 24 * 3600.0

_log = logging.getLogger(__name__)

# Parsed wait records keyed by path, valid while the scandir (mtime_ns, size) is unchanged. The warm
# engine is long-lived, so a steady idle tick opens no record file: an open costs ~1.4ms on a loaded
# Windows box, which over 50 records broke the 50ms tick budget.
_RECORDS: dict = {}


def _cached_records(root: Path, directory: Path) -> list:
    """`(name, record)` for each `.json` wait record in `directory`, sorted by name; unreadable ones skipped."""
    idle_watch.note_path(directory)
    try:
        entries = sorted((e for e in os.scandir(directory) if e.name.endswith(".json")), key=lambda e: e.name)
    except FileNotFoundError:
        return []
    except OSError:
        idle_watch.note_unknown()
        return []
    out = []
    seen = set()
    for entry in entries:
        key = entry.path
        seen.add(key)
        idle_watch.note_path(key)
        try:
            st = entry.stat()
        except OSError:
            continue
        sig = (st.st_mtime_ns, st.st_size)
        hit = _RECORDS.get(key)
        if hit is not None and hit[0] == sig:
            record = hit[1]
        else:
            record = stage_wait.read(root, entry.name[: -len(".json")])
            if record is None:
                _RECORDS.pop(key, None)
                continue
            _RECORDS[key] = (sig, record)
        out.append((entry.name, record))
    for stale in [k for k in _RECORDS if k not in seen and os.path.dirname(k) == str(directory)]:
        del _RECORDS[stale]
    return out


#: Seconds a quiet wait's remembered verdict stands when its read set is unchanged: it bounds what no file shows
#: (a session's pid, a clock).
REVALIDATE_S = 300.0

_READ_EVENTS = ("open", "os.listdir", "os.scandir")
_READING = threading.local()


class _Reading:
    """The paths one wait's evaluation opened or listed, the moment time alone could change its answer, and whether
    the answer must be recomputed next sweep (`volatile`)."""

    __slots__ = ("paths", "due", "volatile")

    def __init__(self) -> None:
        self.paths: set = set()
        self.due: Optional[float] = None
        self.volatile = False

    def merge(self, other: "_Reading") -> None:
        self.paths |= other.paths
        self.volatile = self.volatile or other.volatile
        if other.due is not None:
            self.due = other.due if self.due is None else min(self.due, other.due)


def _audit(event: str, args: tuple) -> None:
    """Record each open and listing of the evaluating thread into its innermost `_Reading`."""
    if event not in _READ_EVENTS:
        return
    stack = getattr(_READING, "stack", None)
    if not stack:
        return
    target = args[0] if args else None
    if isinstance(target, (str, bytes, os.PathLike)):
        name = os.fsdecode(target)
        if os.path.isabs(name) and not name.endswith((".py", ".pyc")):
            stack[-1].paths.add(name)


sys.addaudithook(_audit)


@contextlib.contextmanager
def _reading() -> Iterator[_Reading]:
    """Collect the reads made inside the block; on exit they also count for the enclosing block."""
    stack = _READING.__dict__.setdefault("stack", [])
    found = _Reading()
    stack.append(found)
    try:
        yield found
    finally:
        stack.pop()
        if stack:
            stack[-1].merge(found)


def _note_volatile() -> None:
    """The innermost evaluation's answer must be recomputed next sweep (a delivery nobody took, a deferred verdict)."""
    stack = getattr(_READING, "stack", None)
    if stack:
        stack[-1].volatile = True


def _note_due(epoch: float) -> None:
    stack = getattr(_READING, "stack", None)
    if stack:
        top = stack[-1]
        top.due = epoch if top.due is None else min(top.due, epoch)


def _verdict(root: Path, blocker: dict, memo: dict, home: Optional[Path]) -> blocker_check.Verdict:
    """`blocker_check`'s verdict of one typed blocker, memoised per sweep; a failing check reads `pending`.

    A `run_landed` blocker on a halted owner reads as that owner's `live` verdict, so the owner is refired. The reads
    and deadline of the check are kept with the verdict, so every wait sharing it counts them."""
    kind, ref = blocker["kind"], blocker["ref"]
    key = (kind, ref, blocker.get("row"), blocker.get("expect"), blocker.get("mtime_after"))
    held = memo.get(key)
    if held is not None:
        stack = getattr(_READING, "stack", None)
        if stack:
            stack[-1].merge(memo[("reading", key)])
        return held
    with _reading() as reading:
        found = _check(root, blocker, home)
        mtime = found.payload.get("marker_mtime")
        if isinstance(mtime, (int, float)) and found.state == blocker_check.LIVE:
            _note_due(float(mtime) + UNDRIVEN_HALT_AGE_S)
    memo[key] = found
    memo[("reading", key)] = reading
    return found


def _check(root: Path, blocker: dict, home: Optional[Path]) -> blocker_check.Verdict:
    """The uncached check behind `_verdict`; a failing check reads `pending` and keeps the wait volatile."""
    kind, ref = blocker["kind"], blocker["ref"]
    stack = getattr(_READING, "stack", None)
    if stack:
        if blocker.get("repo") is not None or str(ref).startswith(blocker_check.SPOOL_REF_PREFIX):
            _note_volatile()
        elif kind == "file_state":
            stack[-1].paths.add(str(Path(root) / str(ref).replace("\\", "/")))
        elif kind == "oracle_check" and isinstance(blocker.get("row"), str):
            try:
                stack[-1].paths.add(str(pending_oracle.flag_path(root, str(ref), blocker["row"])))
            except (OSError, ValueError):
                _note_volatile()
        elif kind not in ("run_end", "run_landed", "remote_run"):
            _note_volatile()
    try:
        if kind == "run_end":
            found = blocker_check._run_end(root, ref, home)
        elif kind == "run_landed":
            found = blocker_check._run_landed(root, ref)
            if found.state == blocker_check.PENDING:
                owner = blocker_check._run_end(root, ref, home)
                if owner.state == blocker_check.LIVE and owner.payload.get("sizing_rel"):
                    found = owner
        else:
            found = blocker_check.evaluate(root, blocker)
    except Exception:  # noqa: BLE001 -- one blocker's failing check must not strand the other waiters
        _log.warning("stranded-wait check of %s %s failed", kind, ref, exc_info=True)
        found = blocker_check.Verdict(blocker_check.PENDING, {})
        _note_volatile()
    return found


def _drop_and_start(root: Path, path: Path, record: dict, cleared: set, proceeded: set) -> Optional[dict]:
    """With the record locked: drop the `(kind, ref)` pairs in `cleared` and `proceeded` (the latter recorded under
    `proceeded_without`) and start the record when no blocker is left. The started record, else None."""
    typed = stage_wait.typed_blockers(record)
    record.setdefault("recovery_blockers", typed)
    left = [b for b in typed if (b["kind"], b["ref"]) not in (cleared | proceeded)]
    record["typed_blockers"] = left
    record["blockers"] = sorted({b["ref"] for b in left})
    if proceeded:
        record["proceeded_without"] = sorted({*(record.get("proceeded_without") or ()), *(ref for _, ref in proceeded)})
    if left:
        stage_wait._write_quiet(path, record)
        return None
    return stage_wait._start_cleared(root, path, record, ended={ref for _, ref in cleared | proceeded})


def _apply_drop(root: Path, path: Path, cleared: set, proceeded: set) -> Optional[dict]:
    """`_drop_and_start` on the freshly read record; None for a record that is gone, started or held for the PM."""
    with stage_wait._lock, stage_wait._record_lock(path):
        record = stage_wait.read(root, path.stem)
        if not record or record.get("started") or record.get("status") == STATUS_ATTENTION:
            return None
        return _drop_and_start(root, path, record, cleared, proceeded)


def _notify_waiter_em(root: Path, path: Path, blocker: dict, payload: dict, now: float, record: dict) -> dict:
    """Tell the waiter's repo EM that the wait is held: one bridge message naming the waiter run id, the blocker
    kind and ref, the seconds waited and both clearing actions. Targets in order: the waiter record's own
    `session_id`, then `unlanded_ask._live_repo_ems(root)`; an ended session passes to the next, a failed delivery
    stops the walk. Returns `em_notice`: `{target, sent_at}`, both None when nobody was told (retried next sweep).
    Never the Group EM."""
    from coordinator_core.ops.dispatch_emit import halt_pauses

    kind, ref = blocker["kind"], blocker["ref"]
    waited = max(0.0, now - float(record.get("parked_at") or now))
    undriven = payload.get("undriven_s")
    why = "no live driver" + (f", undriven {int(undriven)}s" if undriven is not None else "")
    hold = path.with_suffix(HOLD_SUFFIX)
    clearing = f"delete {hold} to proceed without it"
    if kind in ("run_end", "run_landed"):
        clearing = f"resume the blocker with `{halt_pauses.resume_command_for(ref)}`, or {clearing}"
    line = f"stage wait of {path.stem} is held on {kind} {ref} ({why}) after {int(waited)}s."
    entry = {"line": line, "call": clearing}
    return notify_waiter_owner(root, record.get("session_id"), entry, now)


def notify_waiter_owner(root: Path, session_id: Optional[str], entry: dict, now: float) -> dict:
    """Send `entry` to the waiter's `session_id`, then each `unlanded_ask._live_repo_ems(root)`; an ended session
    passes to the next, a failed delivery stops the walk. Returns `{target, sent_at}`, both None when nobody was told."""
    from coordinator_core.ops.dispatch_emit import unlanded_ask

    targets: list = []
    for candidate in [session_id, *unlanded_ask._live_repo_ems(root)]:
        if isinstance(candidate, str) and candidate and candidate not in targets:
            targets.append(candidate)
    for target in targets:
        sent = unlanded_ask._wake(target, entry)
        if sent:
            return {"target": target, "sent_at": now}
        if sent is None:
            break
    _note_volatile()
    return {"target": None, "sent_at": None}


_RUN_SUFFIX = re.compile(r"-\d{8}T\d{6}-[0-9a-f]{6}$")


def _landed_run(root: Path, run_id: str, plan_rel: Optional[str]) -> Optional[bool]:
    """True when `run_id` reads landed (halt marker status `landed`, or `unlanded_ask.landed_work`); None while
    `landed_work`'s one uncached verdict is spent."""
    from coordinator_core.ops.dispatch_emit import ask_contract, halted_run, unlanded_ask

    try:
        marker = halted_run.read_strict_run(ask_contract.record_dir(root, run_id))
    except (ValueError, halted_run.UnreadableHaltRecord):
        marker = None
    if marker is not None and marker.get("status") == halted_run.STATUS_LANDED:
        return True
    return unlanded_ask.landed_work(root, run_id, plan_rel)


def _own_ask_landed(root: Path, waiter: str, record: dict) -> Optional[str]:
    """The run id under which the waiter's own ask landed (the waiter itself, else a sibling run of the same ask: the
    same id up to its `-<timestamp>-<tag>` tail), `""` when none landed, None while a verdict is deferred. A minted,
    never-ran waiter has no halt marker, so only a sibling can prove it."""
    from coordinator_core.ops.dispatch_emit import ask_contract, unlanded_ask

    sizing = record.get("sizing_rel")
    plan = (unlanded_ask._sizing_info(root, sizing) or {}).get("plan") if sizing else None
    candidates = [waiter]
    stem = _RUN_SUFFIX.sub("", waiter)
    if stem != waiter and re.search(r"-[0-9a-f]{6}$", stem):
        try:
            siblings = sorted(e.name for e in os.scandir(ask_contract.record_dir(root, waiter).parent) if e.is_dir())
        except (OSError, ValueError):
            siblings = []
        candidates += [s for s in siblings if s != waiter and _RUN_SUFFIX.sub("", s) == stem]
    deferred = False
    for run_id in candidates:
        verdict = _landed_run(root, run_id, plan)
        if verdict:
            return run_id
        deferred = deferred or verdict is None
    return None if deferred else ""


def _retire_landed(root: Path, path: Path, landed_under: str) -> Optional[dict]:
    """End a waiter whose own ask landed: the record is started and stamped `retired_landed` with no resume, no
    hold and no notice; the action dict, None when the record is gone, started or already held."""
    with stage_wait._lock, stage_wait._record_lock(path):
        record = stage_wait.read(root, path.stem)
        if not record or record.get("started") or record.get("status") == STATUS_ATTENTION:
            return None
        if not stage_wait._claim_start(path, record):
            return None
        record.update(
            started=True, started_at=time.time(), retired_landed=landed_under, typed_blockers=[], blockers=[]
        )
        stage_wait._write_quiet(path, record)
    return {"waiter": path.stem, "owner": landed_under, "action": "retired-landed"}


def _surface(root: Path, path: Path, blocker: dict, payload: dict, now: float) -> Optional[dict]:
    """Hold the waiter and tell its repo EM: the engine-owned `<waiter>.hold` marker, record `status: attention`
    with `hold` and `em_notice`. A held record is left as is. Never writes a PM flag. A waiter whose own ask has
    landed (itself or a sibling run) is retired instead and raises nothing; a deferred landed verdict holds the
    surfacing to the next sweep."""
    kind, ref = blocker["kind"], blocker["ref"]
    record = stage_wait.read(root, path.stem)
    if not record or record.get("started") or record.get("status") == STATUS_ATTENTION:
        return None
    if record.get("resume_action") != "close_landed":
        landed_under = _own_ask_landed(root, path.stem, record)
        if landed_under is None:
            _note_volatile()
            return None
        if landed_under:
            return _retire_landed(root, path, landed_under)
    waited = max(0.0, now - float(record.get("parked_at") or now))
    hold = path.with_suffix(HOLD_SUFFIX)
    notice: dict = {"target": None, "sent_at": None}
    with stage_wait._lock, stage_wait._record_lock(path):
        fresh = stage_wait.read(root, path.stem)
        if not fresh or fresh.get("started") or fresh.get("status") == STATUS_ATTENTION:
            return None
        try:
            hold.write_text(
                json.dumps({"waiter": path.stem, "kind": kind, "ref": ref, "held_at": now}) + "\n", encoding="utf-8"
            )
        except OSError:
            _log.warning("stranded-wait hold marker for %s on %s failed", path.stem, ref, exc_info=True)
            return None
        fresh.update(
            status=STATUS_ATTENTION,
            hold=str(hold),
            em_notice=notice,
            attention={"kind": kind, "ref": ref, "flagged_at": now, "waited_s": round(waited, 1)},
            deadline=now + _ATTENTION_DEADLINE_S,
        )
        stage_wait._write_quiet(path, fresh)
    notice = _notify_waiter_em(root, path, blocker, payload, now, record)
    with stage_wait._lock, stage_wait._record_lock(path):
        held = stage_wait.read(root, path.stem)
        if held and held.get("hold") == str(hold) and held.get("status") == STATUS_ATTENTION:
            held["em_notice"] = notice
            stage_wait._write_quiet(path, held)
    return {"waiter": path.stem, "owner": ref, "action": STATUS_ATTENTION, "hold": str(hold), "em_notice": notice}


def hold_close_landed(root: Path, waiter: dict, sha: Optional[str], reason: str) -> None:
    """A `close_landed` resume the handler refused: reopen the start claim, hold the park behind the `<waiter>.hold`
    marker, tell the waiter's repo EM, record `status: attention`; deleting the marker resumes by `refire`."""
    run_id = waiter["run_id"]
    path = stage_wait._path(root, run_id)
    moment = time.time()
    fields: dict = {
        "started": False,
        "status": STATUS_ATTENTION,
        "attention": {"kind": "close_landed", "ref": run_id, "sha": sha, "reason": reason, "resume_action": "refire"},
        "deadline": moment + _ATTENTION_DEADLINE_S,
    }
    if path is not None:
        try:
            stage_wait._claim_path(path, stage_wait.read(root, run_id) or {}).unlink()
        except OSError:
            pass
        hold = path.with_suffix(HOLD_SUFFIX)
        try:
            hold.write_text(
                json.dumps({"waiter": run_id, "kind": "close_landed", "ref": run_id, "held_at": moment}) + "\n",
                encoding="utf-8",
            )
            fields["hold"] = str(hold)
        except OSError:
            _log.warning("stranded-wait hold marker for %s failed", run_id, exc_info=True)
        record = stage_wait.read(root, run_id)
        if record and "hold" in fields:
            try:
                fields["em_notice"] = _notify_waiter_em(
                    root, path, {"kind": "close_landed", "ref": run_id}, {"reason": reason}, moment, record
                )
            except Exception:  # noqa: BLE001 -- an undeliverable notice never blocks the hold
                _log.warning("stranded-wait close_landed notice for %s failed", run_id, exc_info=True)
    run_token._stamp_resume(root, run_id, fields)


def _hold_tick(
    root: Path, path: Path, record: dict, memo: dict, home: Optional[Path], now: float, actions: list, resumes: list,
) -> None:
    """A held park whose hold marker still stands: end it when the held blocker's verdict turned cleared (the
    blocker is dropped as cleared, the marker removed), else retry an `em_notice` nobody received."""
    held = record.get("attention") or {}
    blocker = next(
        (b for b in stage_wait.typed_blockers(record) if (b["kind"], b["ref"]) == (held.get("kind"), held.get("ref"))),
        None,
    )
    close_landed = blocker is None and held.get("kind") == "close_landed" and bool(held.get("ref"))
    if close_landed:
        blocker, state, payload = {"kind": "close_landed", "ref": held["ref"]}, None, {"reason": held.get("reason")}
    elif blocker is None:
        return
    else:
        state, payload = _verdict(root, blocker, memo, home)
    if state == blocker_check.CLEARED:
        with stage_wait._lock, stage_wait._record_lock(path):
            fresh = stage_wait.read(root, path.stem)
            if not fresh or fresh.get("started") or fresh.get("status") != STATUS_ATTENTION:
                return
            for field in ("attention", "status", "hold", "em_notice"):
                fresh.pop(field, None)
            woken = _drop_and_start(root, path, fresh, {(blocker["kind"], blocker["ref"])}, set())
        try:
            path.with_suffix(HOLD_SUFFIX).unlink()
        except OSError:
            pass
        actions.append({"waiter": path.stem, "owner": blocker["ref"], "action": "wake"})
        if woken is not None:
            resumes.append((woken, payload.get("sha") if blocker["kind"] == "run_landed" else None))
        return
    if (record.get("em_notice") or {}).get("sent_at") is not None:
        return
    notice = _notify_waiter_em(root, path, blocker, payload, now, record)
    if notice["sent_at"] is None:
        return
    with stage_wait._lock, stage_wait._record_lock(path):
        fresh = stage_wait.read(root, path.stem)
        if not fresh or fresh.get("started") or fresh.get("status") != STATUS_ATTENTION:
            return
        fresh["em_notice"] = notice
        stage_wait._write_quiet(path, fresh)
    actions.append({"waiter": path.stem, "owner": blocker["ref"], "action": "em-notice", "em_notice": notice})


def _attention_tick(
    root: Path, path: Path, record: dict, memo: dict, home: Optional[Path], now: float, actions: list, resumes: list,
) -> None:
    """A held park ends when its hold marker (or a legacy PM flag file) is gone: the blocker it names is dropped,
    recorded under `proceeded_without`, and the record is woken with `pm_resolved` once none is left. While a hold
    marker stands, `_hold_tick` watches for the blocker clearing."""
    flag = record.get("hold") or record.get("flag")
    if not isinstance(flag, str) or not flag:
        return
    stack = getattr(_READING, "stack", None)
    if stack:
        stack[-1].paths.add(flag)
    if os.path.exists(flag):
        if record.get("hold"):
            _hold_tick(root, path, record, memo, home, now, actions, resumes)
        return
    with stage_wait._lock, stage_wait._record_lock(path):
        fresh = stage_wait.read(root, path.stem)
        if not fresh or fresh.get("started") or fresh.get("status") != STATUS_ATTENTION:
            return
        held = fresh.pop("attention", None) or {}
        fresh.pop("status", None)
        fresh.pop("flag", None)
        fresh.pop("hold", None)
        fresh.pop("em_notice", None)
        fresh["pm_resolved"] = True
        if held.get("resume_action") in stage_wait.RESUME_ACTIONS:
            fresh["resume_action"] = held["resume_action"]
        gone = {(held["kind"], held["ref"])} if held.get("ref") and held.get("kind") != "close_landed" else set()
        woken = _drop_and_start(root, path, fresh, set(), gone)
    if woken is not None:
        resumes.append((woken, None))
        actions.append({"waiter": path.stem, "owner": held.get("ref"), "action": "pm-resolved"})


def _owner_refire(
    root: Path, path: Path, owner: str, sizing_rel: str, halt_kind: Optional[str], memo: Optional[dict] = None,
) -> Optional[dict]:
    """Admit a cleared owner or release the waiter when the owner's work has landed; `memo` shares one sizing
    lookup per `sizing_rel` across a sweep."""
    from coordinator_core.ops.dispatch_emit import unlanded_ask

    cache = memo if memo is not None else {}
    key = ("sizing-info", sizing_rel)
    if key not in cache:
        cache[key] = unlanded_ask._sizing_info(root, sizing_rel) or {}
    landed = unlanded_ask.landed_work(root, owner, cache[key].get("plan"))
    if landed is None:
        _note_volatile()
    if landed is None or (not landed and not cache[key]):
        return None
    witness = None if landed else stage_wait._holder_witness(root, owner, halt_kind)
    if not landed and witness is None:
        return None
    with stage_wait._lock, stage_wait._record_lock(path):
        record = stage_wait.read(root, path.stem)
        if not record or record.get("started") or owner not in (record.get("blockers") or ()):
            return None
        if landed:
            if record.get("resume_action") == "close_landed":
                return {"waiter": path.stem, "owner": owner, "action": "landed-sha-needed"}
            gone = {(b["kind"], b["ref"]) for b in stage_wait.typed_blockers(record) if b["ref"] == owner}
            woken = _drop_and_start(root, path, record, gone, set())
            return {"waiter": path.stem, "owner": owner, "action": "owner-landed", "woken": woken}
        counts = dict(record.get("owner_refires") or {})
        attempt = int(counts.get(owner, 0)) + 1
        if not stage_wait._spool_holder_recovery(
            root, owner, sizing_rel, attempt, source=SOURCE, reason="stranded-wait: owner dependencies cleared",
            witness=witness,
        ):
            return None
        counts[owner] = attempt
        record["owner_refires"] = counts
        stage_wait._write_quiet(path, record)
        return {"waiter": path.stem, "owner": owner, "action": "owner-refire", "attempt": attempt}


def _never_lands(root: Path, record: dict, ref: str) -> bool:
    """True when the `run_landed` blocker `ref` cannot land for this waiter: an unparked run that never started
    (`predecessor_run.never_started`), or a run parked on a `run_landed` run bound to the waiter's own sizing (a
    mutual wait through the waiter's lineage). False on any unreadable source: the wait stands."""
    try:
        from coordinator_core.ops.dispatch_emit import predecessor_run

        theirs = stage_wait.read(root, ref)
        if theirs is None:
            return predecessor_run.never_started(root, ref)
        mine = record.get("sizing_rel")
        if not (isinstance(mine, str) and mine):
            return False
        want = run_token.normalize_sizing_rel(root, mine)
        for blocker in theirs.get("typed_blockers") or ():
            if blocker.get("kind") != "run_landed":
                continue
            bound = (run_token._read_rec(root, blocker.get("ref")) or {}).get("sizing_rel")
            if isinstance(bound, str) and bound and run_token.normalize_sizing_rel(root, bound) == want:
                return True
        return False
    except Exception:  # noqa: BLE001 -- an unreadable source keeps the wait
        return False


def _tick_record(
    root: Path, path: Path, record: dict, memo: dict, home: Optional[Path], now: float, actions: list, resumes: list,
) -> None:
    """Evaluate one un-started record's typed blockers and act: drop the cleared, refire a halted owner, hold or
    proceed past a dead one."""
    cleared: set = set()
    shas: list = []
    dead: list = []
    refire: list = []
    for blocker in record.get("typed_blockers") or ():
        key = (blocker["kind"], blocker["ref"])
        state, payload = _verdict(root, blocker, memo, home)
        refirable = state == blocker_check.LIVE and payload.get("sizing_rel")
        if (
            blocker["kind"] == "run_landed" and state != blocker_check.CLEARED and not refirable
            and _never_lands(root, record, blocker["ref"])
        ):
            cleared.add(key)
            continue
        if state == blocker_check.CLEARED:
            cleared.add(key)
            if key[0] == "run_landed" and payload.get("sha"):
                shas.append(payload["sha"])
        elif state == blocker_check.DEAD:
            dead.append((blocker, payload))
        elif state == blocker_check.LIVE and payload.get("sizing_rel"):
            refire.append((blocker, payload))
    surface = record.get("on_blocker_dead", stage_wait.ON_BLOCKER_DEAD[0]) != "proceed"
    if dead and surface:
        if cleared:
            _apply_drop(root, path, cleared, set())
        acted = _surface(root, path, dead[0][0], dead[0][1], now)
        if acted is not None:
            actions.append(acted)
        return
    proceeded: set = set()
    for blocker, payload in dead:
        if not payload.get("sizing_rel"):
            proceeded.add((blocker["kind"], blocker["ref"]))
    for blocker, payload in refire:
        owner = blocker["ref"]
        acted = _owner_refire(root, path, owner, payload["sizing_rel"], payload.get("halted"), memo)
        if acted is None:
            if surface and float(payload.get("undriven_s") or 0.0) >= UNDRIVEN_HALT_AGE_S:
                acted = _surface(root, path, blocker, payload, now)
            if acted is None:
                continue
            actions.append(acted)
            continue
        woken = acted.pop("woken", None)
        if acted["action"] == "landed-sha-needed":
            acted = _surface(root, path, blocker, payload, now)
            if acted is None:
                continue
        actions.append(acted)
        if woken:
            resumes.append((woken, None))
    if cleared or proceeded:
        woken = _apply_drop(root, path, cleared, proceeded)
        if woken is not None:
            ref = sorted(ref for _, ref in cleared | proceeded)[-1]
            actions.append({"waiter": path.stem, "owner": ref, "action": "wake" if cleared else "proceed-without-owner"})
            resumes.append((woken, shas[0] if shas else None))


#: Quiet waits: path -> (wait file signature, `{read path: signature}`, moment the judgement lapses, moment it was made).
_WAITS: dict = {}


def _wait_unchanged(path: Path, now: float) -> bool:
    """True when the wait at `path` was judged quiet and neither its file, anything that judgement read, nor its
    deadline has changed; its reads are then watched for `idle_watch` and nothing is read again."""
    held = _WAITS.get(path)
    if held is None:
        return False
    file_sig, reads, due, stamped = held
    if now < stamped or now >= due or _stat_sig(path) != file_sig:
        return False
    if any(_stat_sig(read) != sig for read, sig in reads.items()):
        return False
    _watch(path, reads, due)
    return True


def _watch(path: Path, reads: dict, due: float) -> None:
    idle_watch.note_path(path)
    for read in reads:
        idle_watch.note_path(read)
    idle_watch.note_due(due)


def _remember_wait(path: Path, reading: _Reading, now: float, file_sig: Optional[tuple], quiet: bool) -> None:
    """Keep a quiet judgement of the wait at `path` with the signatures of what it read; anything else (an action, a
    write, a volatile answer, a read touched within `idle_watch.RECENT_MTIME_NS`) is judged again next sweep."""
    _WAITS.pop(path, None)
    reads = {read: _stat_sig(read) for read in reading.paths}
    recent = idle_watch.RECENT_MTIME_NS
    if not quiet or file_sig is None or any(sig is not None and abs(time.time_ns() - sig[0]) < recent for sig in reads.values()):
        idle_watch.note_unknown()
        return
    due = now + REVALIDATE_S if reading.due is None else min(now + REVALIDATE_S, reading.due)
    _WAITS[path] = (file_sig, reads, due, now)
    _watch(path, reads, due)


def sweep(root: Path, now: Optional[float] = None) -> list[dict]:
    """One pass over `root`'s un-started stage waits; the actions taken (`owner-refire`, `proceed-without-owner`,
    `wake`, `attention`, `pm-resolved`), each with its `waiter` and `owner`. Idempotent: a second pass with
    nothing changed acts on nothing."""
    moment = time.time() if now is None else now
    from coordinator_core.ops.dispatch_emit import unlanded_ask

    unlanded_ask.new_landed_window()
    directory = stage_wait._wait_dir(Path(root))
    if directory is None:
        return []
    home = run_token._record_home(Path(root))
    memo: dict = {}
    actions: list[dict] = []
    resumes: list = []
    entries = _cached_records(Path(root), directory)
    unstarted = {directory / name for name, record in entries if not record.get("started")}
    for gone in [p for p in _WAITS if p.parent == directory and p not in unstarted]:
        del _WAITS[gone]
    for name, record in entries:
        if record.get("started"):
            continue
        path = directory / name
        if _wait_unchanged(path, moment):
            continue
        before = (len(actions), len(resumes), _stat_sig(path))
        with _reading() as reading:
            if record.get("status") == STATUS_ATTENTION:
                _attention_tick(root, path, record, memo, home, moment, actions, resumes)
            else:
                _tick_record(root, path, record, memo, home, moment, actions, resumes)
        quiet = before == (len(actions), len(resumes), _stat_sig(path)) and not reading.volatile
        _remember_wait(path, reading, moment, before[2], quiet and unlanded_ask._landed_window[0] > 0)
    for waiter, sha in resumes:
        try:
            run_token._resume_stage_waiter(root, waiter, sha=sha)
        except Exception:  # noqa: BLE001 -- one waiter's resume failure must not strand the others
            _log.warning("stranded-wait resume of %s failed", waiter.get("run_id"), exc_info=True)
    return actions


def _roster_path() -> Optional[Path]:
    try:
        from coordinator_core._settings_home import settings_home

        return settings_home() / ROSTER_FILE
    except Exception:  # noqa: BLE001 -- no settings home: only served repos are swept
        return None


#: Roster text parsed once per file stat: path -> (mtime_ns, ctime_ns, size, inode, recorded repos).
_ROSTER_MEMO: dict = {}
_ROSTER_SETTLE_NS = 2_000_000_000


def _recorded_repos(path: Path) -> set:
    """The roster's recorded repos; the file is read again only when its stat changed or it was written
    within the last two seconds (two writes can share a timestamp)."""
    try:
        st = path.stat()
    except OSError:
        _ROSTER_MEMO.pop(path, None)
        return set()
    sig = (st.st_mtime_ns, st.st_ctime_ns, st.st_size, st.st_ino)
    memo = _ROSTER_MEMO.get(path)
    if memo is not None and memo[0] == sig and time.time_ns() - st.st_mtime_ns >= _ROSTER_SETTLE_NS:
        return set(memo[1])
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        _ROSTER_MEMO.pop(path, None)
        return set()
    repos = data.get("repos") if isinstance(data, dict) else None
    recorded = {r for r in repos if isinstance(r, str)} if isinstance(repos, list) else set()
    _ROSTER_MEMO[path] = (sig, frozenset(recorded))
    return recorded


#: Branch-checkout eligibility verdicts: repo -> (registered roots, `.git` signature, HEAD path, HEAD signature).
_ELIGIBLE: dict = {}


def _stat_sig(path: Path) -> Optional[tuple]:
    try:
        st = os.stat(path)
    except OSError:
        return None
    return (st.st_mtime_ns, st.st_ctime_ns, st.st_size, st.st_ino)


def _eligible(root: Path, registered: frozenset[Path]) -> bool:
    """`recovery_roots.eligible`, but a repo already judged eligible on a branch checkout opens no HEAD file
    again while its registration, `.git` entry and HEAD stat are unchanged and HEAD is older than two seconds.
    Only an eligible branch-ref verdict is remembered; every other verdict is recomputed."""
    key = str(root)
    try:
        resolved = Path(root).resolve()
        hit = _ELIGIBLE.get(key)
        if resolved not in registered or recovery_roots.served_root_excluded(resolved):
            hit = None
        git_sig = _stat_sig(resolved / ".git")
        if hit is not None and hit[0] == registered and hit[1] == git_sig and git_sig is not None:
            head_sig = _stat_sig(hit[2])
            if head_sig is not None and head_sig == hit[3] and time.time_ns() - head_sig[0] >= _ROSTER_SETTLE_NS:
                return True
    except (OSError, RuntimeError, ValueError):
        return False
    _ELIGIBLE.pop(key, None)
    verdict = recovery_roots.eligible(root, registered)
    if verdict:
        try:
            head = recovery_roots.resolve_git_dir(resolved) / "HEAD"
            head_sig = _stat_sig(head)
            with head.open("rb") as stream:
                ref = stream.readline(1024).rstrip(b"\r\n")
            if head_sig is not None and ref.startswith(b"ref: refs/heads/"):
                _ELIGIBLE[key] = (registered, _stat_sig(resolved / ".git"), head, head_sig)
        except (OSError, RuntimeError, ValueError):
            pass
    return verdict


def _roster(served: list, registered: frozenset[Path]) -> list:
    """Remember eligible served roots and revalidate before sweeping.
    Ineligible remembered roots stay in the on-disk roster without being swept.
    """
    path = _roster_path()
    names = {str(root) for root in served}
    if path is None:
        return sorted(names)
    recorded = _recorded_repos(path)
    if not names <= recorded:
        try:
            atomic_write_bytes(
                path, json.dumps({"repos": sorted(recorded | names)}).encode("utf-8"), preserve_mode=False
            )
        except OSError:
            _log.warning("unlanded-repos roster write failed", exc_info=True)
    return sorted(names | {
        name for name in recorded - names if _eligible(Path(name), registered)
    })


def swept_repos(served: Iterable[object], registered: frozenset[Path]) -> list:
    """The repos whose waiters the tick starts and whose halted runs `unlanded_ask.tick` resumes: served plus recorded, without a repo on hold.

    invariant: the idle tick drains the spool of every one of them; an entry written for a repo it does not drain waits
    until some session there sends a request."""
    return [repo for repo in _roster([Path(str(root)) for root in served], registered) if not automatic_recovery_held(repo)]


#: CPU seconds of the tick's own thread after which `_unlanded_pass` leaves the remaining repos to the next tick.
#: Each repo has a limit of its own; without this one a box with many repos pays all of them in a single tick.
UNLANDED_PASS_CPU_S = 0.2
_unlanded_next: list = []


def _unlanded_pass(repos: list, now: Optional[float]) -> bool:
    """`unlanded_ask.tick` over `repos`; each call is guarded so one repo's failure stops no other.

    Past `UNLANDED_PASS_CPU_S` it stops, and the next pass begins with the repo it did not reach."""
    from coordinator_core.ops.dispatch_emit import unlanded_ask

    acted = False
    kept = {str(repo) for repo in repos}
    idle_watch.GATE.retain(
        lambda key: not (isinstance(key, tuple) and key[:1] == (_UNLANDED_GATE_KEY,)) or key[1] in kept
    )
    moment = time.time() if now is None else now
    first = next((at for at, repo in enumerate(repos) if str(repo) in _unlanded_next), 0)
    _unlanded_next.clear()
    began = time.thread_time()
    for repo in [*repos[first:], *repos[:first]]:
        if time.thread_time() - began >= UNLANDED_PASS_CPU_S:
            _unlanded_next.append(str(repo))
            break
        try:
            if idle_watch.GATE.run(
                (_UNLANDED_GATE_KEY, str(repo)), lambda repo=repo: bool(unlanded_ask.tick(Path(repo), now)), moment
            ):
                acted = True
        except Exception:  # noqa: BLE001 -- one repo's failure must not stop the others
            _log.warning("unlanded-ask tick failed for %s", repo, exc_info=True)
    return acted


def on_idle_tick(
    repos: Iterable[object], now: Optional[float] = None, after_sweep: Optional[Callable[[], None]] = None
) -> bool:
    """Run `sweep`, then `unlanded_ask.tick`, over the served plus recorded repos (`swept_repos`); True when
    any wait was acted on or the tick acted. `after_sweep`, when given, is called between the two halves (a CPU
    booking hook; its failure is logged and ignored). Never raises."""
    registered = recovery_roots.registered_roots()
    served = [
        root for root in map(Path, repos)
        if _eligible(root, registered) and not automatic_recovery_held(root)
    ]
    any_acted = False
    from coordinator_core.ops.dispatch_emit import auto_resume_gate, unlanded_ask

    auto_resume_gate.since()  # the first tick after the install is this box's switch-on
    try:
        swept = swept_repos(served, registered)
    except Exception:  # noqa: BLE001 -- an unreadable record leaves the served repos
        _log.warning("recorded-repo listing failed", exc_info=True)
        swept = served
    kept = {str(repo) for repo in swept}
    idle_watch.GATE.retain(lambda key: not (isinstance(key, tuple) and key[:1] == (_GATE_KEY,)) or key[1] in kept)
    for repo in swept:
        try:
            unlanded_ask.new_landed_window()
            if idle_watch.GATE.run((_GATE_KEY, str(repo)), lambda repo=repo: bool(sweep(Path(str(repo)), now)),
                                   time.time() if now is None else now):
                any_acted = True
        except Exception:  # noqa: BLE001 -- no stranded-wait failure may escape the idle tick
            _log.warning("stranded-wait sweep failed for %s", repo, exc_info=True)
    if after_sweep is not None:
        try:
            after_sweep()
        except Exception:  # noqa: BLE001 -- a booking hook never stops the unlanded pass
            _log.warning("stranded-wait after-sweep hook failed", exc_info=True)
    try:
        if _unlanded_pass(swept, now):
            any_acted = True
    except Exception:  # noqa: BLE001 -- no unlanded-ask failure may escape the idle tick
        _log.warning("unlanded-ask pass failed", exc_info=True)
    return any_acted
