"""Move the running engine checkout to its upstream and swap the warm pair onto it.

`percolate.dest_refresh.fast_forward_consumer` refuses the running engine unless a publish handover is
held. This is the holder for a box whose round published from another clone, and for a box a peer's
publish left behind: hold new ops, drain the legs in flight for a bounded time, fast-forward under the
publish marker, then `handover.start_successor_pair_in_hold`, which stops the old pair only once the
successor answers. Run as its own process (`python engine_roll.py --clone PATH`): the server it replaces
cannot wait out its own stop. It lives under `warm` because the published engine ships no `percolate.round`.

Over SSH on a Mac the new server cannot be started, so `--clone` hands the roll to a process in the desktop
session through `roll_request`: it writes a request, the box's Unimatrix login agent starts
`--serve-requests`, which claims the request, rolls and writes the result, and the caller prints that
result and exits by its `ok` (`roll_needs_desktop_session` when nothing took it).

INVARIANT: a dirty, diverged or unfetchable clone is reported and never touched; a lapsed drain moves
nothing and the next pass tries again. A live headless fire, or a run a session drives in-session, runs its code from the checkout, so a roll waits
while the box has one, and while a hold is set (`--hold REASON`, cleared by `--release-hold`); `--now` skips
only the live-fire wait.

`--clone PATH --back-to SHA` returns the checkout to an ancestor. It sets the hold before anything moves and
never clears it, so the updater cannot bring the abandoned build back.
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path
from typing import Callable, Optional

#: Longest a roll parks new ops while legs in flight finish; a lapse moves nothing.
ROLL_DRAIN_BOUND_SECS = 20.0
#: Longest the swap waits for the successor to answer before leaving the old pair serving.
ROLL_LATE_BUDGET_SECS = 60.0
#: Longest a finished roll waits for the front door; above `front_door.ELECTION_RETRY_SECS`.
FRONT_DOOR_WAIT_SECS = 80.0
SCRIPT = "coordinator_core/warm/engine_roll.py"
HOLD_NAME = "engine-roll-hold.json"
_FIRE_MODULE = "coordinator_core.ops.workflow_fire.headless"


class _NotMoved(Exception):
    """Raised inside the hold when the checkout did not move, so no successor is started."""

    def __init__(self, result) -> None:
        super().__init__(getattr(result, "reason", "") or "already level")
        self.result = result


def _preload() -> None:
    """Import every module the swap uses before the checkout under this process changes."""
    from coordinator_core.ops.ceremony import detached_spawn  # noqa: F401
    from coordinator_core.warm import (  # noqa: F401
        breadcrumb,
        client,
        fail_open_friction,
        front_door,
        handover,
        live_runs,
        pair_stop,
        roll_request,
        skew,
        supervisor,
        swap_window_report,
        telemetry,
    )


def hold_path() -> Path:
    from coordinator_core._settings_home import machine_local_dir

    return machine_local_dir() / HOLD_NAME


def standing_hold() -> Optional[str]:
    """The reason of a set hold (its path when it names none), or None. Every updater asks this one
    function before it fetches, moves or installs; a hold that cannot be read counts as set."""
    try:
        held = hold_path()
        if not held.exists():
            return None
    except Exception as exc:  # noqa: BLE001 -- fail closed
        return f"unreadable ({type(exc).__name__}: {exc})"
    try:
        return str(json.loads(held.read_text(encoding="utf-8")).get("reason") or "") or str(held)
    except (OSError, ValueError, AttributeError):
        return str(held)


def live_fire_pids() -> list[int]:
    """Pids of this box's running headless fire drivers, from one process scan (interpreters only)."""
    import psutil

    out = []
    for proc in psutil.process_iter(["name"]):
        if not (proc.info["name"] or "").lower().startswith("python"):
            continue
        try:
            if _FIRE_MODULE in proc.cmdline():
                out.append(proc.pid)
        except (psutil.NoSuchProcess, psutil.AccessDenied, psutil.ZombieProcess):
            continue
    return sorted(out)


def _standing_wait(now: bool, *, own_hold: bool = False) -> Optional[dict]:
    """The payload naming why this box may not move yet (a set hold, a live fire, else a live in-session run), or None.
    `own_hold`: the caller is a rollback, which keeps the hold set while it moves."""
    held = None if own_hold else standing_hold()
    if held is not None:
        return {"outcome": "roll_held", "ok": False, "reason": f"hold set: {held}"}
    pids = [] if now else live_fire_pids()
    if pids:
        listed = ", ".join(str(p) for p in pids)
        return {"outcome": "roll_waiting_fires", "ok": False, "reason": f"live fires run from this engine: pid {listed}"}
    if now:
        return None
    from coordinator_core.warm import live_runs

    driven = live_runs.find_session_driven_runs()
    if driven:
        return {
            "outcome": "roll_waiting_fires",
            "ok": False,
            "reason": f"live in-session runs: {live_runs.format_session_runs(driven)}",
        }
    return None


def pinned_back(clone: Path) -> Optional[bytes]:
    """HEAD's `_engine_source_head` bytes when the record on disk differs (a swap whose successor never
    answered leaves the old one pinned), else None."""
    from coordinator_core.git.run import run_git
    from coordinator_core.warm import skew

    disk = skew.read_engine_source_head_bytes(clone)
    shown = run_git(["-C", str(clone), "show", "HEAD:coordinator_core/_engine_source_head"])
    head = (shown.stdout or "").strip() if shown.returncode == 0 else ""
    if disk is None or not head or disk.strip() == head.encode("utf-8"):
        return None
    return (head + "\n").encode("utf-8")


def level_stamp(clone: Path) -> None:
    """Put HEAD's `_engine_stamp` back when a swap left the superseded one pinned on disk. Best-effort."""
    from coordinator_core.git.run import run_git
    from coordinator_core.warm import skew

    disk = skew.read_engine_stamp_bytes(clone)
    shown = run_git(["-C", str(clone), "show", "HEAD:coordinator_core/_engine_stamp"])
    head = (shown.stdout or "").strip() if shown.returncode == 0 else ""
    if disk is not None and head and disk.strip() != head.encode("utf-8"):
        skew.replace_engine_stamp_bytes(clone, (head + "\n").encode("utf-8"))


def refresh_installs(clone: Path) -> dict:
    """Bring the settings-home installs level with `clone`: the Unimatrix installed copy (router and relays),
    the installer copy under the Vibe home, byte copies of `claude-author`, the `coordinator-invoke` launcher and the stored engine floor
    verdict. Each leg reports its own outcome; never raises."""
    out: dict = {}
    try:
        from coordinator_core._settings_home import settings_home

        home = settings_home()
    except Exception as exc:  # noqa: BLE001
        return {"error": f"{type(exc).__name__}: {exc}"}
    try:
        from coordinator_core.install import klabauter_freshness_apply

        done = klabauter_freshness_apply.refresh_unimatrix_if_stale(clone, home)
        out["unimatrix"] = (
            "current"
            if done is None
            else f"refreshed {len(done.get('copied') or [])} file(s), router {'restarted' if done.get('router') else 'kept'}"
        )
    except Exception as exc:  # noqa: BLE001
        out["unimatrix"] = f"error: {type(exc).__name__}: {exc}"
    try:
        router = klabauter_freshness_apply.settle_router(clone, home)
        if router is not None:
            out["router"] = router
    except Exception as exc:  # noqa: BLE001
        out["router"] = f"error: {type(exc).__name__}: {exc}"
    try:  # without the job no pass moves the box links to the new code
        job = klabauter_freshness_apply.ensure_link_job(clone, home)
        if job is not None:
            out["link_job"] = job
    except Exception as exc:  # noqa: BLE001
        out["link_job"] = f"error: {type(exc).__name__}: {exc}"
    try:
        from coordinator_core.install import klabauter_freshness_apply

        upgraded = klabauter_freshness_apply.refresh_installer_copies(clone, home)
        out["vibe"] = f"refreshed {len(upgraded)} installer copy(ies)" if upgraded else "current"
    except Exception as exc:  # noqa: BLE001
        out["vibe"] = f"error: {type(exc).__name__}: {exc}"
    try:
        replaced = klabauter_freshness_apply.refresh_claude_author_copies(clone, home)
        if replaced is not None:
            out["claude_author"] = "refreshed " + ", ".join(map(str, replaced)) if replaced else "current"
    except Exception as exc:  # noqa: BLE001
        out["claude_author"] = f"error: {type(exc).__name__}: {exc}"
    try:
        from coordinator_core.install import door_install

        bin_dst = home / "bin"
        drift = door_install.launcher_engine_stamp_drift(bin_dst, clone)
        if drift:
            door_install.install_door(bin_dst, clone, check_only=False)
        still = door_install.launcher_engine_stamp_drift(bin_dst, clone)
        out["launcher"] = f"stale: {still}" if still else ("rebuilt" if drift else "current")
    except (Exception, SystemExit) as exc:  # noqa: BLE001 -- a failed compile exits via SystemExit
        out["launcher"] = f"error: {type(exc).__name__}: {exc}"
    try:
        from coordinator_core.content_root import read_content_root
        from coordinator_core.install import engine_floor_decide

        out["engine_floor"] = engine_floor_decide.decide_engine_floor(read_content_root(), sys.executable).line
    except Exception as exc:  # noqa: BLE001 -- the other legs' results must survive
        out["engine_floor"] = f"error: {type(exc).__name__}: {exc}"
    return out


def _swap(clone: Path, move: Callable[[], Optional[bytes]], *, now: bool = False, own_hold: bool = False) -> dict:
    """Run `move` under the handover and publish holds, then swap the pair. `move` raises `_NotMoved` to
    end without a swap; its return, when not None, is the new source-head record."""
    from coordinator_core.warm import breadcrumb, handover, live_runs, pair_stop, skew

    if breadcrumb.publish_marker_held(breadcrumb.svc_dir(clone)) or breadcrumb.handover_pending_held(clone):
        return {"outcome": "roll_busy", "ok": False, "reason": "another publish handover holds this engine"}
    with breadcrumb.hold_handover_pending(clone):
        # trap: a fire can start between `roll`'s check and this hold; from here new ops park.
        standing = _standing_wait(now, own_hold=own_hold)
        if standing:
            return standing
        waiting, held_s = live_runs.drain_for_handover(clone, bound_s=ROLL_DRAIN_BOUND_SECS)
        if waiting:
            return {"outcome": "roll_waiting", "ok": False, "reason": live_runs.format_refusal(waiting, held_s)}
        with breadcrumb.hold_publish_marker(clone, holder="engine-roll"):
            blocked = pair_stop.probe_pair_terminable(clone)
            if blocked:
                return {
                    "outcome": "roll_blocked",
                    "ok": False,
                    "reason": "; ".join(f"pid={p} role={r} {why}" for p, r, why in blocked),
                }
            old_stamp = skew.read_engine_stamp_bytes(clone)
            old_head = skew.read_engine_source_head_bytes(clone)
            new_head = move()
            swapped = handover.start_successor_pair_in_hold(
                clone,
                old_stamp=old_stamp,
                old_source_head=old_head,
                new_source_head=new_head,
                late_budget_secs=ROLL_LATE_BUDGET_SECS,
            )
    if swapped:
        return {"outcome": "rolled", "ok": True, "reason": ""}
    return {
        "outcome": "successor_unanswered",
        "ok": False,
        "reason": "the checkout moved but the new server did not answer; the old one still serves",
    }


def _roll(clone: Path, *, fast_forward: Optional[Callable] = None, now: bool = False) -> dict:
    """Bring `clone` level with its upstream and its warm pair onto the result. Never raises.

    Moves nothing while a hold is set or, unless `now`, while a headless fire or an in-session run is live on this box."""
    clone = Path(clone)
    payload: dict = {"clone": str(clone)}
    try:
        _preload()
        from coordinator_core.ops.ceremony import detached_spawn
        from coordinator_core.warm import engine_converge

        standing = _standing_wait(now)
        if standing:
            return {**payload, **standing}
        if detached_spawn.desktop_session_refused():
            return {
                **payload,
                "outcome": "roll_needs_desktop_session",
                "ok": False,
                "reason": "macOS will not start the new server from an SSH session; nothing was moved. "
                "`--clone` hands the roll to the desktop session's login agent; a direct call can run this from "
                "a session on the Mac's desktop, or leave it to that box's own converge",
            }
        ff = fast_forward or engine_converge._default_fast_forward
        first = ff(clone)
        new_head: Optional[bytes] = None
        deferred = bool(getattr(first, "deferred_to_roll", False))
        if not deferred:
            if getattr(first, "ok", False) and not first.behind and not getattr(first, "fast_forwarded", False):
                new_head = pinned_back(clone)
            if new_head is None:
                if getattr(first, "ok", False):
                    level_stamp(clone)
                payload.update(
                    outcome=engine_converge._outcome(first), ok=bool(first.ok), reason=first.reason or ""
                )
                return payload

        def move() -> Optional[bytes]:
            if deferred:
                result = ff(clone, own_hold=True)
                if not getattr(result, "fast_forwarded", False):
                    raise _NotMoved(result)
            return new_head

        try:
            payload.update(_swap(clone, move, now=now))
            if payload["ok"]:
                level_stamp(clone)
        except _NotMoved as exc:
            payload.update(
                outcome=engine_converge._outcome(exc.result), ok=bool(exc.result.ok), reason=str(exc)
            )
    except Exception as exc:  # noqa: BLE001 -- the outcome is recorded, never raised at a caller
        payload.update(outcome="error", ok=False, reason=f"{type(exc).__name__}: {exc}")
    return payload


def _git_out(clone: Path, args: list) -> str:
    from coordinator_core.git.run import run_git

    done = run_git(["-C", str(clone), *args])
    if done.returncode != 0:
        raise RuntimeError(f"git {args[0]} failed: {(done.stderr or done.stdout or '').strip()[:300]}")
    return (done.stdout or "").strip()


def _changed_files(clone: Path) -> list:
    """Tracked files changed on disk, the engine's own stamp records left out."""
    from percolate.round_derived import REGENERATED_BASENAMES

    own = {"coordinator_core/" + name for name in REGENERATED_BASENAMES}
    changed = _git_out(clone, ["diff", "--name-only", "-z", "HEAD"])
    return [p for p in changed.split("\0") if p and p not in own]


def _move_back(clone: Path, target: str) -> None:
    """Put the checked-out branch and its files at `target`, its stamp records included."""
    from percolate.round_derived import REGENERATED_BASENAMES

    stamps = [p for name in sorted(REGENERATED_BASENAMES) if (clone / (p := "coordinator_core/" + name)).exists()]
    tracked = _git_out(clone, ["ls-files", "-z", "--", *stamps]).split("\0") if stamps else []
    if any(tracked):
        _git_out(clone, ["checkout", "--", *[p for p in tracked if p]])
    # `--keep` refuses to overwrite a changed file, where `--hard` would discard it.
    _git_out(clone, ["reset", "-q", "--keep", target])


def roll_back(clone: Path, target: str, *, reason: str = "", now: bool = False, refresh: Optional[Callable] = None) -> dict:
    """Return `clone` to `target`, an ancestor of its HEAD, and its warm pair and installs with it. Never raises.

    invariant: the hold is set before anything moves and is never cleared here; a refusal leaves it set too."""
    from coordinator_core.warm import engine_converge

    clone = Path(clone)
    payload: dict = {"clone": str(clone)}
    try:
        _preload()
        from coordinator_core.ops.ceremony import detached_spawn

        lib = str(Path(__file__).resolve().parents[2] / "coordinator" / "lib")
        if lib not in sys.path:
            sys.path.insert(0, lib)
        if not hold_path().exists():
            why = f"held for a rollback to {target}" + (f": {reason}" if reason else "")
            engine_converge._record(hold_path(), {"reason": why, "set_at": time.time()})
        payload["hold"] = str(hold_path())
        if detached_spawn.desktop_session_refused():
            return {**payload, "outcome": "roll_needs_desktop_session", "ok": False,
                    "reason": "macOS will not start the new server from an SSH session; nothing was moved"}
        sha = _git_out(clone, ["rev-parse", "--verify", f"{target}^{{commit}}"])
        head = _git_out(clone, ["rev-parse", "HEAD"])
        payload.update({"from": head, "to": sha})
        if sha not in _git_out(clone, ["rev-list", head]).split():
            return {**payload, "outcome": "refused", "ok": False, "reason": f"{target} is not an ancestor of HEAD"}
        changed = _changed_files(clone)
        if changed:
            return {**payload, "outcome": "refused_dirty", "ok": False,
                    "reason": f"changed tracked files: {', '.join(changed[:8])}"}

        def move() -> None:
            _move_back(clone, sha)

        payload.update(_swap(clone, move, now=now, own_hold=True))
        if payload["ok"]:
            payload["outcome"] = "rolled_back"
            level_stamp(clone)
            payload["installs"] = (refresh or refresh_installs)(clone)
        elif payload["outcome"] == "successor_unanswered":
            from coordinator_core.warm import pair_stop

            # trap: the server left running saw its files change and refuses every call, even with them back;
            # `ensure_serving` below starts a fresh one.
            _move_back(clone, head)
            pair_stop.stop_warm_pair(clone)
            payload["reason"] = f"the server at {target} did not answer; the checkout is back at {head[:12]}"
    except Exception as exc:  # noqa: BLE001 -- the outcome is recorded, never raised at a caller
        payload.update(outcome="error", ok=False, reason=f"{type(exc).__name__}: {exc}")
    if not payload.get("ok") and payload.get("outcome") not in _NO_RESTART_OUTCOMES:
        payload["server"] = ensure_serving(clone)
    return payload


def roll(
    clone: Path, *, fast_forward: Optional[Callable] = None, now: bool = False, refresh: Optional[Callable] = None
) -> dict:
    """`_roll`, then, on an `ok` outcome (rolled or already level), the settings-home installs brought level
    with `clone` under `installs`. A refused or failed roll leaves them alone."""
    payload = _roll(clone, fast_forward=fast_forward, now=now)
    if payload.get("ok"):
        payload["installs"] = (refresh or refresh_installs)(Path(clone))
    elif payload.get("outcome") not in _NO_RESTART_OUTCOMES:
        payload["server"] = ensure_serving(Path(clone))
    return payload


#: invariant: another holder owns the server, or none can be started from here; a restart would race or fail.
_NO_RESTART_OUTCOMES = frozenset({"roll_busy", "roll_needs_desktop_session"})


def server_alive(clone: Path) -> bool:
    from coordinator_core.warm import breadcrumb

    crumb = breadcrumb.read_breadcrumb(clone) or {}
    pid, epoch = crumb.get("pid"), crumb.get("stable_pid_start_epoch")
    return isinstance(pid, int) and bool(
        breadcrumb.stable_pid_alive(pid, stored_start_epoch=str(epoch) if epoch is not None else "")
    )


def ensure_serving(clone: Path) -> str:
    """After a roll that did not finish, start a warm server if none answers. Never raises.

    trap: a refused roll moves nothing, but a peer's fast-forward of the same checkout changes the
    stamp under the running server, which then exits; nothing else restarts it until the next client call."""
    try:
        from coordinator_core.warm import breadcrumb, handover

        if server_alive(clone):
            return "running"
        with breadcrumb.hold_publish_marker(clone, holder="engine-roll"):
            ok = handover.start_successor_pair_in_hold(clone, late_budget_secs=ROLL_LATE_BUDGET_SECS)
        return "restarted" if ok else "restart_unanswered"
    except Exception as exc:  # noqa: BLE001 -- the roll outcome is already recorded
        return f"error: {type(exc).__name__}: {exc}"


def wait_for_front_door(clone: Path, bound_s: float = FRONT_DOOR_WAIT_SECS) -> Optional[float]:
    """Seconds until the front door answered, starting one if none boots; None when it never did."""
    from coordinator_core.warm import front_door

    started = time.monotonic()
    while front_door.ensure_front_door(clone) is None:
        if time.monotonic() - started >= bound_s:
            return None
        time.sleep(0.25)
    return round(time.monotonic() - started, 1)


def _run_roll(clone: Path, now: bool) -> dict:
    """Roll `clone`, stamp the check time and the source head, and record the payload in engine-converge.json."""
    from coordinator_core.warm import engine_converge, skew

    payload = {"checked_at": time.time(), **roll(clone, now=now)}
    if payload.get("ok"):
        waited = wait_for_front_door(clone)
        payload["front_door_wait_s"] = waited
        if waited is None:
            payload.update(
                ok=False,
                outcome="front_door_unanswered",
                reason=f"the engine is level but its front door did not answer in {FRONT_DOOR_WAIT_SECS:g}s",
            )
        router = str((payload.get("installs") or {}).get("router") or "")
        if payload["ok"] and router.startswith("error"):
            payload.update(ok=False, outcome="router_not_ours", reason=f"the engine is level but its messages are not: {router}")
    head = skew.read_engine_source_head_bytes(clone) or b""
    payload["source_head"] = head.decode("utf-8", "replace").strip()
    try:
        engine_converge._record(engine_converge.record_path(), payload)
    except OSError as exc:
        payload["record_error"] = str(exc)
    return payload


def main(argv: Optional[list] = None) -> int:
    import argparse

    from coordinator_core.warm import engine_converge

    parser = argparse.ArgumentParser(description="Roll the running engine checkout to its upstream.")
    what = parser.add_mutually_exclusive_group(required=True)
    what.add_argument("--clone")
    what.add_argument("--hold", metavar="REASON", help="stop this box updating its engine until --release-hold")
    what.add_argument("--release-hold", action="store_true")
    what.add_argument(
        "--serve-requests",
        action="store_true",
        help="roll for the SSH callers whose requests wait in this box's desktop session, then exit",
    )
    parser.add_argument("--back-to", metavar="SHA", help="with --clone: return to this ancestor and keep the updates held")
    parser.add_argument("--reason", default="", help="with --back-to: recorded in the hold")
    parser.add_argument("--now", action="store_true", help="do not wait for live fires; a hold still stops it")
    args = parser.parse_args(argv)
    if args.back_to and not args.clone:
        parser.error("--back-to needs --clone")
    if args.hold is not None:
        engine_converge._record(hold_path(), {"reason": args.hold, "set_at": time.time()})
        print(json.dumps({"outcome": "hold_set", "ok": True, "path": str(hold_path())}))
        return 0
    if args.release_hold:
        hold_path().unlink(missing_ok=True)
        print(json.dumps({"outcome": "hold_released", "ok": True, "path": str(hold_path())}))
        return 0
    if args.serve_requests:
        from coordinator_core.warm import roll_request

        served = roll_request.serve(lambda clone, now: _run_roll(Path(clone), now))
        print(json.dumps(served))
        return 0
    clone = Path(args.clone)
    if args.back_to:
        from coordinator_core.warm import skew

        payload = {"checked_at": time.time(), **roll_back(clone, args.back_to, reason=args.reason, now=args.now)}
        payload["source_head"] = (skew.read_engine_source_head_bytes(clone) or b"").decode("utf-8", "replace").strip()
        engine_converge._record(engine_converge.record_path(), payload)
        print(json.dumps(payload))
        return 0 if payload.get("ok") else 1
    payload = _run_roll(clone, args.now)
    if payload.get("outcome") == "roll_needs_desktop_session":
        from coordinator_core.warm import roll_request

        handed = roll_request.hand_over(clone, args.now)
        if handed.get("performed_by") == roll_request.PERFORMED_BY:
            payload = handed  # the desktop side already recorded it in engine-converge.json
        else:
            payload = {**payload, **handed}
    print(json.dumps(payload))
    return 0 if payload.get("ok") else 1


if __name__ == "__main__":
    # trap: run as a script, sys.path[0] is `warm/`, whose module names must not shadow anything.
    _here = Path(__file__).resolve().parent
    sys.path[:] = [str(_here.parents[1])] + [p for p in sys.path if Path(p or ".").resolve() != _here]
    from coordinator_core.install.native_engine import run_instead

    # The native roll starts the new server before it moves a file; it calls back here for a release without one.
    run_instead(str(_here.parents[1]), "engine-roll", *sys.argv[1:], wait=True)
    sys.exit(main())
