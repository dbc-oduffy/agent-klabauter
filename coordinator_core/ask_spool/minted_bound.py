"""Idle-tick enforcement of the minted-run bound: a named halt cause from positive witnesses, and adoption of a dead submitter's runs.

Entry points: `on_idle_tick` (the warm engine idle loop), `classify_cause`, `adopt_or_surface`, `halt_on_tool_gate_refusal`
(a nested tool-gate refusal halts the outer fire and clears its minted marker), and the CLI
`python -m coordinator_core.ask_spool.minted_bound --root <repo> [--dry-run]`. Stat and JSON reads only: no git, no subprocess.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import sys
import threading
import time
from pathlib import Path
from typing import Any, Iterable, Iterator, Optional

#: Precedence order: the first witness that holds names the cause.
CAUSES = ("session_dead", "engine_restart", "launcher_absent", "no_witness")

MINTED_BOUND_TICK_INTERVAL_S = 60.0
SCAN_BUDGET_SECONDS = 0.2

_LAST_TICK: dict = {}


def _stage_epoch(stage: dict) -> Optional[float]:
    """Epoch of the run-stage's last activity stamp, else its start stamp; None when neither parses."""
    from coordinator_core.ops import warp_run_deliverable as wrd

    seen = wrd._stamp_epoch(stage.get("last_activity_at"))
    return seen if seen is not None else wrd._stamp_epoch(stage.get("started_at"))


def _spool_index(root: Path) -> dict:
    """`{run_id: (spool_id, header, path)}` over the `.minted` spool entries within the sweep lookback window; empty when unreadable."""
    from coordinator_core.ask_spool import drain, record

    found: dict = {}
    try:
        now = time.time()
        with os.scandir(record.spool_dir(str(root))) as it:
            for e in it:
                if not e.name.endswith(record.MINTED_SUFFIX):
                    continue
                if now - e.stat().st_mtime > drain.MINTED_SWEEP_LOOKBACK_SECONDS:
                    continue
                try:
                    header, _ = record.read_entry(e.path)
                except (OSError, ValueError):
                    continue
                rid = header.get("run_id")
                if isinstance(rid, str) and rid not in found:
                    found[rid] = (e.name[: -len(record.MINTED_SUFFIX)], header, e.path)
    except OSError:
        return {}
    return found


def _spool_entry(root: Path, run_id: str, index: Optional[dict] = None) -> Optional[tuple]:
    """`(spool_id, header, path)` of the `.minted` spool entry naming `run_id`, within the sweep lookback window; None when absent.

    `index` is a `_spool_index` the caller built once for a whole pass."""
    return (index if index is not None else _spool_index(root)).get(run_id)


def classify_cause(
    root: Path, run_id: str, stage: dict, *, engine_boot_epoch: Optional[float], header: Optional[dict] = None
) -> tuple[str, str]:
    """`(cause, witness sentence)` naming why `run_id` went silent; `cause` is one of `CAUSES`.

    invariant: `session_dead` rests on `host_gone`/`terminal_receipt_dead` only and `engine_restart` on a boot epoch
    the caller passed; idle age never yields a verdict. `header` is the run's spool entry header when the caller holds it."""
    from coordinator_core.ask_spool import drain
    from coordinator_core.ops.dispatch_emit import staged_stall
    from coordinator_core.ops.dispatch_emit.ask_contract import RUN_DIR_ROOT
    from coordinator_core.ops.workflow_fire import run_feed
    from coordinator_core.session import host_session_registry

    root = Path(root)
    sid = stage.get("session_id")
    checked = []
    if isinstance(sid, str) and sid:
        try:
            if host_session_registry.host_gone(sid):
                return "session_dead", f"submitter session {sid} has no live host process (host_gone)"
            if host_session_registry.terminal_receipt_dead(sid):
                return "session_dead", f"submitter session {sid} recorded a terminal exit receipt for a dead process"
        except Exception:  # noqa: BLE001 - a witness that cannot be read is not a witness
            pass
        checked.append("session host/terminal receipt: alive or unrecorded")
    else:
        checked.append("session host/terminal receipt: no session id on the run")
    try:
        fires = staged_stall.fire_records_for_run(root, run_id)
    except Exception:  # noqa: BLE001
        fires = []
    if engine_boot_epoch is None:
        checked.append("engine restart: boot epoch not known")
    else:
        if header is None:
            entry = _spool_entry(root, run_id)
            header = entry[1] if entry else {}
        engine_fired = bool(header.get("minted_here")) or bool(fires)
        if engine_fired:
            seen = _stage_epoch(stage)
            if seen is not None and seen < engine_boot_epoch:
                return "engine_restart", (
                    f"engine-fired run last active {int(engine_boot_epoch - seen)}s before the engine's boot epoch"
                )
            for _, rec in fires:
                try:
                    gone = run_feed._owner_gone(rec)
                except Exception:  # noqa: BLE001
                    gone = False
                if gone:
                    return "engine_restart", "the fire record's driver process no longer runs"
            checked.append("engine restart: run active since boot, fire driver alive or unrecorded")
        else:
            checked.append("engine restart: run was not engine-fired")
    if not fires and not drain._has_run_dir(root / RUN_DIR_ROOT / run_id):
        return "launcher_absent", "no fire record and no run dir beyond submission.json: no launcher ever started it"
    checked.append("launcher: a fire record or run dir exists")
    return "no_witness", "no positive witness; checked: " + "; ".join(checked)


DEAD_SUBMITTER_ORPHAN = "dead-submitter-orphan"


def _submitter_dead_basis(root: Path, stage: dict) -> Optional[tuple]:
    """`(session_id, basis)` when the run's submitter session reads positively dead; None for any indeterminate witness."""
    sid = stage.get("session_id")
    if not (isinstance(sid, str) and sid):
        return None
    try:
        from coordinator_core.ops.dispatch_emit.blocker_check import _POSITIVE_DEAD_BASES
        from coordinator_core.session import external_registry, liveness

        if external_registry.host_gone(sid):
            return sid, "host_gone"
        if external_registry.terminal_receipt_dead(sid):
            return sid, "terminal_receipt_dead"
        live, basis = liveness.session_live_with_basis(sid, cwd=str(root))
    except Exception:  # noqa: BLE001 - a witness that cannot be read is not a witness
        return None
    return (sid, basis) if live is False and basis in _POSITIVE_DEAD_BASES else None


def _adoptable_script(root: Path, run_id: str, header: Optional[dict]) -> Path:
    """The run's workflow script: the spool header's `script_path` when it names one, else the run-dir default."""
    from coordinator_core.ask_spool import drain

    return drain._minted_script(root, header or {}, run_id)


def adopt_or_surface(root: Path, run_id: str, stage: dict, header: Optional[dict], now: float) -> str:
    """`adopted`, `released` or `surfaced` for a run whose submitter session is dead.

    Adopted: a never-started run with a spool entry and its workflow script (the header's `script_path`, else the run-dir
    default) gets an engine-owed fire (`minted_here` stamp plus `_owe_fire`), which `_fire_minted` fires; idempotent, since
    the owed-fire file makes the next sweep skip it.
    Released: a never-started run that cannot be adopted (no spool entry or no script) whose submitter is positively dead is
    halted with cause `DEAD_SUBMITTER_ORPHAN` and its minted entry and live token cleared.
    Surfaced: any other run, noticed to the live G-EM (never adopted: launcher children have no spool entry). Never raises."""
    from coordinator_core.ask_spool import drain, notice, record

    root = Path(root)
    try:
        sid = header.get("spool_id") if header else None
        entry = (sid, header, record.entry_path(str(root), sid, record.MINTED_SUFFIX)) if isinstance(sid, str) else _spool_entry(root, run_id)
        never_started = stage.get("stage") == "minted" and not stage.get("plan_started_at") and "phase" not in stage
        script = _adoptable_script(root, run_id, entry[1] if entry is not None else header)
        if entry is not None and never_started and script.is_file():
            sid, hdr, path = entry
            if not (hdr.get("fired") or os.path.exists(drain._retry_path(str(root), sid))):
                _, payload = record.read_entry(path)
                drain._rewrite(path, {**hdr, "minted_here": True, "adopted_at": now}, payload)
                drain._owe_fire(str(root), sid, now)
            return "adopted"
        dead = _submitter_dead_basis(root, stage) if never_started else None
        if dead is not None:
            age = max(0.0, now - (_stage_epoch(stage) or now))
            reason = (
                f"{DEAD_SUBMITTER_ORPHAN}: submitter session {dead[0]} is positively dead ({dead[1]}) and the run never "
                "launched; it has no launchable spool entry or workflow script. Instead: re-fire the ask."
            )
            if drain._halt_minted_without_dispatch(root, run_id, dead[0], age, cause=reason):
                _clear_minted(root, run_id)
                return "released"
        gem = drain._gem_session()
        if gem:
            notice.append_never_launched_notice(str(root), gem, run_id, max(0.0, now - (_stage_epoch(stage) or now)), "surfaced")
    except Exception:  # noqa: BLE001 - adoption failing leaves the run for the sweep's halt
        pass
    return "surfaced"


#: Halt kind of a run whose nested tool gate returned `ok: false`.
HALT_TOOL_GATE_REFUSED = "tool_gate_refused"
#: Outward exit code of a fire whose nested tool gate refused.
TOOL_GATE_REFUSED_EXIT = 1


def tool_gate_refusal(gate: object) -> Optional[dict]:
    """The typed infrastructure refusal record of a tool-gate result that returned `ok: false`; None for any other result.

    A gate result carrying a typed `refusal` (missing launcher, its paths, the install remedy) is returned as is; an
    `ok: false` result with none yields a record whose message is the gate's own `message`/`error`/`advisory` text."""
    if not isinstance(gate, dict) or gate.get("ok") is not False:
        return None
    typed = gate.get("refusal")
    if isinstance(typed, dict) and typed.get("kind") == "infrastructure_refusal":
        return typed
    text = next((gate[k] for k in ("message", "error", "advisory") if isinstance(gate.get(k), str) and gate[k]), "")
    return {
        "kind": "infrastructure_refusal",
        "reason": "tool_gate_failed",
        "launchers": [],
        "remedy": "",
        "settings_home_selection": gate.get("settings_home_selection", ""),
        "message": text or "the tool gate returned ok:false with no detail",
    }


def _clear_minted(root: Path, run_id: str) -> None:
    """Drop the run's `.minted` spool entry and live token record so no minted marker outlives the halt; never raises."""
    try:
        entry = _spool_entry(root, run_id)
        if entry is not None:
            os.unlink(entry[2])
    except OSError:
        pass
    try:
        from coordinator_core.ops.dispatch_emit import run_token

        run_token.consume(root, run_id)
    except Exception:  # noqa: BLE001 - the halt marker already ends the run
        pass


def halt_on_tool_gate_refusal(
    root: Path, run_id: str, gate: object, *, sizing_rel: Optional[str] = None, leg: str = "tool-gate"
) -> Optional[dict]:
    """Turn a nested tool-gate `ok: false` into the outer fire's outcome; None when `gate` did not refuse.

    Lands `halted.json` (kind `HALT_TOOL_GATE_REFUSED`, reason = the typed refusal's message, nested-refusal evidence
    `leg`/`exit_code`/`committed`/`reply`), stamps the run stage `halted` and clears the minted spool entry and token.
    Returns `{status: "halted", exit_code, refusal, halted_by}`: `exit_code` is nonzero for the fire to exit with and
    `halted_by` is the shape `returned_halt.land_returned_halt` accepts. Shared by every fire that runs the tool gate."""
    refusal = tool_gate_refusal(gate)
    if refusal is None:
        return None
    from coordinator_core.ops.dispatch_emit import ask_contract, halted_run

    root = Path(root)
    message = str(refusal.get("message", ""))
    evidence = {"leg": leg, "exit_code": TOOL_GATE_REFUSED_EXIT, "committed": False, "reply": message}
    halted_run.write_halt_marker(
        ask_contract.record_dir(root, run_id),
        halted=HALT_TOOL_GATE_REFUSED,
        sizing_rel=sizing_rel,
        reason=message,
        nested_refusal=evidence,
    )
    _clear_minted(root, run_id)
    return {
        "status": "halted",
        "exit_code": TOOL_GATE_REFUSED_EXIT,
        "refusal": refusal,
        "halted_by": {"halted": HALT_TOOL_GATE_REFUSED, "reason": message, **evidence},
    }


_MEMO_LOCK = threading.Lock()


@contextlib.contextmanager
def _one_listing_per_tick() -> Iterator[None]:
    """invariant: only the thread that entered the tick reads the memo; every other thread calls the real
    `wrd._recent_dir_names`, so a concurrent caller never reads a listing taken by another."""
    from coordinator_core.ops import warp_run_deliverable as wrd

    with _MEMO_LOCK:
        real = wrd._recent_dir_names
        seen: dict = {}
        owner = threading.get_ident()

        def memoized(base: Any, now: float, bound: float) -> set:
            if threading.get_ident() != owner:
                return real(base, now, bound)
            key = (str(base), now, bound)
            if key not in seen:
                seen[key] = real(base, now, bound)
            return seen[key]

        wrd._recent_dir_names = memoized
        try:
            yield
        finally:
            wrd._recent_dir_names = real


def _ended_blocker_waiter(root: Path, run_id: str, stage: dict) -> Optional[dict]:
    """The wait record of a parked-halted run (stage `halted` or `minted`) whose blockers have all ended, else None.

    invariant: a parked waiter is exempt from the minted bound only while a blocker is live (`stage_wait.blockers_ended`)."""
    from coordinator_core.ops.dispatch_emit import halted_run, stage_wait
    from coordinator_core.ops.dispatch_emit.ask_contract import HALT_PARKED, record_dir

    if stage.get("stage") not in ("halted", "minted"):
        return None
    try:
        marker = halted_run.read_strict(record_dir(root, run_id)) or {}
    except (OSError, ValueError):
        return None
    if marker.get("status") != halted_run.STATUS_HALTED or marker.get("halted") != HALT_PARKED:
        return None
    return stage_wait.blockers_ended(root, run_id)


def _sweep_ended_blocker_waiters(repo_root: str, now: float) -> None:
    """Start each ended-blocker waiter, then halt `minted_without_dispatch` one still silent a full bound after its start.

    A waiter the terminal sweep cannot start (held, or no sizing) is halted a full bound after this sweep first saw its
    blockers ended (`stage_wait.note_ended_seen`)."""
    from coordinator_core.ask_spool import drain
    from coordinator_core.ops.dispatch_emit import run_token, stage_wait

    root = Path(repo_root)
    bound = drain.MINTED_DISPATCH_DEADLINE_SECONDS
    rows = [r for r in _classify_tree(root, now, None) if r["action"] == "woken_or_surfaced"]
    if not rows:
        return
    run_token.sweep_terminal_waiters(root)
    for row in rows:
        try:
            record = stage_wait.read(root, row["run_id"]) or {}
            started_at = record.get("started_at") if record.get("started") else None
            seen_ended = stage_wait.note_ended_seen(root, row["run_id"], now)
            if isinstance(started_at, (int, float)) and now - started_at < bound:
                continue
            if now - seen_ended < bound:
                continue
            reason = (
                f"{drain.MINTED_WITHOUT_DISPATCH}: the blockers of this stage wait ended and nothing started the run within "
                f"{int(bound)}s (idle {row['idle_s']}s). Instead: re-fire the ask, or start it with dispatch.minted_run start."
            )
            drain.halt_minted_without_dispatch(root, row["run_id"], _stage_session(root, row["run_id"]), float(row["idle_s"] or 0), cause=reason)
        except Exception:  # noqa: BLE001 - one waiter never blocks the rest
            continue


def _stage_session(root: Path, run_id: str) -> Optional[str]:
    """The `session_id` of the run's stage record, None when absent."""
    from coordinator_core.ops.dispatch_emit.ask_contract import read_run_stage

    sid = (read_run_stage(root, run_id) or {}).get("session_id")
    return sid if isinstance(sid, str) and sid else None


MINTED_BLOCKER_ACTION = "surfaced_minted_blocker"
_MINTED_BLOCKER_MARK = ".minted-blocker-surfaced"


def _minted_blocker_waiters(root: Path, now: float) -> list:
    """`[{waiter, blocker, session, age_s}]` for each unstarted stage_wait with a `run_end` blocker that is a minted shell older than the bound.

    invariant: one `minted_shells.shells` scan per call, indexed by run id, and stat+JSON reads of the wait dir only.
    Never raises."""
    try:
        from coordinator_core.ask_spool import drain, minted_shells
        from coordinator_core.ops.dispatch_emit import stage_wait

        directory = stage_wait._wait_dir(root)
        if directory is None or not directory.is_dir():
            return []
        bound = drain.MINTED_DISPATCH_DEADLINE_SECONDS
        index: Optional[dict] = None
        out: list = []
        with os.scandir(directory) as it:
            names = sorted(e.name for e in it if e.name.endswith(".json") and e.is_file())
        for name in names:
            try:
                waiter = name[: -len(".json")]
                record = json.loads((directory / name).read_text(encoding="utf-8"))
                if not isinstance(record, dict) or record.get("started"):
                    continue
                refs = [b["ref"] for b in stage_wait.typed_blockers(record) if b.get("kind") == "run_end"]
                if not refs:
                    continue
                if index is None:
                    index = {s["run_id"]: s for s in minted_shells.shells(root, now=now)}
                for ref in refs:
                    shell = index.get(ref)
                    if shell is None or shell["age_s"] <= bound:
                        continue
                    session = _stage_session(root, waiter) or record.get("session_id")
                    if isinstance(session, str) and session:
                        out.append({"waiter": waiter, "blocker": ref, "session": session, "age_s": shell["age_s"]})
            except Exception:  # noqa: BLE001 - one bad record never blocks the rest
                continue
        return out
    except Exception:  # noqa: BLE001
        return []


def _sweep_minted_blocker_waiters(repo_root: str, now: float) -> None:
    """Append one `unstarted` notice for the minted blocker to each waiter's owner, at most once per waiter+blocker per bound period.

    The throttle marker is a file beside the wait record whose mtime is the last surface. Never raises."""
    try:
        from coordinator_core.ask_spool import drain, notice
        from coordinator_core.ops.dispatch_emit import stage_wait

        root = Path(repo_root)
        bound = drain.MINTED_DISPATCH_DEADLINE_SECONDS
        directory = stage_wait._wait_dir(root)
        if directory is None:
            return
        for row in _minted_blocker_waiters(root, now):
            try:
                mark = directory / f"{row['waiter']}.{row['blocker']}{_MINTED_BLOCKER_MARK}"
                try:
                    if 0 <= now - float(mark.read_text(encoding="utf-8")) < bound:
                        continue
                except (OSError, ValueError):
                    pass
                if notice.append_unstarted_notice(str(root), row["session"], row["blocker"]):
                    mark.write_text(repr(now), encoding="utf-8")
            except Exception:  # noqa: BLE001 - one waiter never blocks the rest
                continue
    except Exception:  # noqa: BLE001
        return


def _run_sweeps(repo_root: str, now: float) -> None:
    from coordinator_core.ask_spool import drain, record
    from coordinator_core.ops import warp_run_deliverable as wrd

    with wrd.one_listing_per_sweep(), _one_listing_per_tick():
        if not record.native_owner():
            drain._sweep_minted_without_dispatch(repo_root, now)
            drain._sweep_stalled_launcher_children(repo_root, now)
        _sweep_ended_blocker_waiters(repo_root, now)
        _sweep_minted_blocker_waiters(repo_root, now)


def on_idle_tick(repos: Iterable[Any], now: Optional[float] = None, engine_boot_epoch: Optional[float] = None) -> bool:
    """Run the two bound sweeps over each served repo at most every `MINTED_BOUND_TICK_INTERVAL_S` per repo; True when any ran.

    The scan budget (`SCAN_BUDGET_SECONDS` process time) is checked between repos; the sweeps themselves are not
    interruptible. `engine_boot_epoch` is accepted for caller compatibility and unused: the sweeps halt on the deadlines alone,
    and only `classify_tree` reads the epoch. Never raises."""
    moment = time.time() if now is None else now
    started = time.process_time()
    ran = False
    try:
        for repo in repos:
            if time.process_time() - started > SCAN_BUDGET_SECONDS:
                break
            try:
                key = str(repo)
                last = _LAST_TICK.get(key)
                if last is not None and 0 <= moment - last < MINTED_BOUND_TICK_INTERVAL_S:
                    continue
                _LAST_TICK[key] = moment
                _run_sweeps(key, moment)
                ran = True
            except Exception:  # noqa: BLE001 - no bound failure may escape the idle tick
                continue
    except Exception:  # noqa: BLE001
        return ran
    return ran


def _planned_action(root: Path, run_id: str, stage: dict, cause: str, entry: Optional[tuple]) -> str:
    if cause == "session_dead":
        never_started = stage.get("stage") == "minted" and not stage.get("plan_started_at") and "phase" not in stage
        script = _adoptable_script(root, run_id, entry[1] if entry is not None else None)
        if entry is not None and never_started and script.is_file():
            return "adopted"
        return "released" if never_started and _submitter_dead_basis(root, stage) is not None else "surfaced"
    if entry is not None and entry[1].get("minted_here") and not entry[1].get("fired"):
        return "fired"
    return "halted"


def classify_tree(root: Path, now: float, engine_boot_epoch: Optional[float] = None) -> list:
    """`[{run_id, stage, idle_s, cause, witness, action}]` for each over-bound minted or in-flight run; reads only."""
    from coordinator_core.ops import warp_run_deliverable as wrd

    with wrd.one_listing_per_sweep():
        with _one_listing_per_tick():
            rows = _classify_tree(root, now, engine_boot_epoch)
        for w in _minted_blocker_waiters(Path(root), now):
            rows.append({
                "run_id": w["waiter"],
                "stage": "minted",
                "idle_s": w["age_s"],
                "cause": "minted_blocker_unstarted",
                "witness": w["blocker"],
                "action": MINTED_BLOCKER_ACTION,
            })
    return rows


def _classify_tree(root: Path, now: float, engine_boot_epoch: Optional[float]) -> list:
    from coordinator_core.ask_spool import drain
    from coordinator_core.ops import warp_run_deliverable as wrd
    from coordinator_core.ops.dispatch_emit.ask_contract import RECORD_DIR_ROOT, read_run_stage

    out: list = []
    spool: Optional[dict] = None
    bound = drain.MINTED_DISPATCH_DEADLINE_SECONDS
    listed = wrd.listing(root / RECORD_DIR_ROOT)
    if listed is None:
        return out
    names = [
        e.name for e in listed
        if e.is_dir and drain._SAFE_NAME.match(e.name) and bound <= now - e.mtime <= drain.MINTED_SWEEP_LOOKBACK_SECONDS
    ]
    for run_id in sorted(names):
        try:
            stage = read_run_stage(root, run_id) or {}
            name = stage.get("stage")
            waiter = _ended_blocker_waiter(root, run_id, stage) if stage else None
            if waiter is None:
                if name not in ("minted", "staged", "executing"):
                    continue
                if wrd._halted(root, run_id) or wrd._landed(root, run_id):
                    continue
                limit = wrd.STAGED_STALE_SECONDS if name == "staged" or "phase" in stage else bound
                if not wrd._stale_at(root, run_id, name, limit, now):
                    continue
            elif wrd._landed(root, run_id):
                continue
            if spool is None:
                spool = _spool_index(root)
            entry = spool.get(run_id)
            cause, witness = classify_cause(
                root, run_id, stage, engine_boot_epoch=engine_boot_epoch, header=entry[1] if entry else {}
            )
            seen = _stage_epoch(stage)
            out.append({
                "run_id": run_id,
                "stage": name,
                "idle_s": int(now - seen) if seen is not None else None,
                "cause": cause,
                "witness": witness,
                "action": "woken_or_surfaced" if waiter is not None else _planned_action(root, run_id, stage, cause, entry),
            })
        except Exception:  # noqa: BLE001 - one unreadable run never blocks the rest
            continue
    return out


def main(argv: Optional[list] = None) -> int:
    parser = argparse.ArgumentParser(prog="minted_bound", description="Classify over-bound minted runs; sweep them unless --dry-run.")
    parser.add_argument("--root", required=True, help="repo root")
    parser.add_argument("--dry-run", action="store_true", help="print the classification; write nothing")
    args = parser.parse_args(argv)
    root = Path(args.root).resolve()
    now = time.time()
    rows = classify_tree(root, now)
    if not args.dry_run:
        _run_sweeps(str(root), now)
    json.dump(rows, sys.stdout, indent=2)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
