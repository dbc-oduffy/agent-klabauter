"""The file handoff that lets an engine roll requested over SSH be carried out by a desktop-session process.

An SSH session cannot start the new warm server on macOS, so the caller (`hand_over`) writes
`<id>.request` under `<machine_local_dir>/engine-roll-requests/` and waits; a process already in the
desktop login session (`serve`, run by `engine_roll.py --serve-requests`) claims it by renaming it to
`<id>.taken`, rolls, and writes `<id>.result` by atomic replace. A reader sees one of: request only
(waiting), taken only (running), taken plus a whole result (done), or none (withdrawn, expired, cleaned).

INVARIANT: exactly one of the caller's withdrawal (`.request` -> `.withdrawn`) and a server's claim
(`.request` -> `.taken`) wins the rename. A missing `.request` alone never means claimed; only `.taken` or
`.result` does.
"""

from __future__ import annotations

import json
import os
import subprocess
import time
import uuid
from pathlib import Path
from typing import Callable, Optional

DIR_NAME = "engine-roll-requests"
LOGIN_AGENT_LABEL = "com.unimatrix.autolink"
PERFORMED_BY = "desktop-session"
#: Longest the caller waits for a desktop-side process to claim its request; also the request's lifetime.
TAKE_BOUND_SECS = 150.0
#: Longest the caller waits for the result once a request is claimed.
RESULT_BOUND_SECS = 600.0
POLL_SECS = 1.0
KICKSTART_TIMEOUT_SECS = 10.0
#: Claimed, finished and withdrawn files older than this are removed by `serve`.
STALE_AGE_SECS = 86400.0


def requests_dir() -> Path:
    """The directory both sides share, under this box's machine-local dir."""
    from coordinator_core._settings_home import machine_local_dir

    return machine_local_dir() / DIR_NAME


def _launchctl_kickstart(label: str) -> None:
    """Ask launchd to run the login agent now. The uid is read here: Windows has no `os.getuid`."""
    subprocess.run(
        ["launchctl", "kickstart", f"gui/{os.getuid()}/{label}"],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        timeout=KICKSTART_TIMEOUT_SECS, check=False,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def _write_json(path: Path, payload: dict) -> None:
    from coordinator_core.atomic_replace import atomic_write_bytes

    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_bytes(path, (json.dumps(payload) + "\n").encode("utf-8"))


def _read_json(path: Path) -> Optional[dict]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def read_state(directory: Path, request_id: str) -> tuple[str, Optional[dict]]:
    """What a reader sees of one request: ("done", result) | ("taken", None) | ("waiting", None) | ("gone", None).

    A result file wins over a taken file; a `.result` is only ever whole because it lands by atomic replace."""
    result = _read_json(directory / f"{request_id}.result")
    if result is not None:
        return "done", result
    if (directory / f"{request_id}.taken").exists() or (directory / f"{request_id}.result").exists():
        return "taken", None
    if (directory / f"{request_id}.request").exists():
        return "waiting", None
    return "gone", None


def _claimed(directory: Path, request_id: str) -> bool:
    return (directory / f"{request_id}.taken").exists() or (directory / f"{request_id}.result").exists()


def _withdraw(directory: Path, request_id: str) -> bool:
    """Rename the request to `.withdrawn` and delete it. False when the rename lost (claimed or discarded)."""
    withdrawn = directory / f"{request_id}.withdrawn"
    try:
        os.rename(directory / f"{request_id}.request", withdrawn)
    except OSError:
        return False
    withdrawn.unlink(missing_ok=True)
    return True


def _cleanup(directory: Path, request_id: str) -> None:
    for suffix in ("taken", "result", "withdrawn", "request"):
        (directory / f"{request_id}.{suffix}").unlink(missing_ok=True)


def hand_over(
    clone: Path,
    now: bool = False,
    *,
    directory: Optional[Path] = None,
    clock: Callable[[], float] = time.time,
    sleep: Callable[[float], None] = time.sleep,
    take_bound: Optional[float] = None,
    result_bound: Optional[float] = None,
    poll: Optional[float] = None,
    launchctl: Optional[Callable[[str], object]] = None,
) -> dict:
    """Ask a desktop-session process to roll `clone` and return its recorded payload (with `performed_by`).

    Returns a payload of the caller's own, never raising on a timeout: `roll_needs_desktop_session` when nothing
    claimed the request within `take_bound` (nothing was moved), `roll_unfinished` when a process claimed it and
    no result came within `result_bound`. An interrupt withdraws the request and re-raises."""
    take_bound = TAKE_BOUND_SECS if take_bound is None else take_bound
    result_bound = RESULT_BOUND_SECS if result_bound is None else result_bound
    poll = POLL_SECS if poll is None else poll
    directory = Path(directory) if directory is not None else requests_dir()
    clone_abs = os.path.abspath(str(clone))
    request_id = uuid.uuid4().hex
    requested_at = clock()
    _write_json(
        directory / f"{request_id}.request",
        {
            "id": request_id,
            "clone": clone_abs,
            "now": bool(now),
            "requested_at": requested_at,
            "expires_at": requested_at + take_bound,
        },
    )
    try:
        (launchctl or _launchctl_kickstart)(LOGIN_AGENT_LABEL)
    except Exception:  # noqa: BLE001 -- best effort: the agent's own 60-second run is the guarantee
        pass
    result_path = directory / f"{request_id}.result"
    try:
        while not _claimed(directory, request_id) and clock() < requested_at + take_bound:
            sleep(poll)
        if not _claimed(directory, request_id):
            if _withdraw(directory, request_id):
                return _nothing_took_it(clone_abs)
            if not _claimed(directory, request_id):
                # the desktop side discarded it as expired
                return _nothing_took_it(clone_abs)
        claimed_at = clock()
        while True:
            _, payload = read_state(directory, request_id)
            if payload is not None:
                _cleanup(directory, request_id)
                return payload
            if clock() >= claimed_at + result_bound:
                return {
                    "clone": clone_abs,
                    "outcome": "roll_unfinished",
                    "ok": False,
                    "reason": f"a desktop-session process took the request but wrote no result within "
                    f"{result_bound:g}s; its result will appear at {result_path}",
                }
            sleep(poll)
    except BaseException:
        if not _claimed(directory, request_id):
            _withdraw(directory, request_id)
        raise


def _nothing_took_it(clone: str) -> dict:
    return {
        "clone": clone,
        "outcome": "roll_needs_desktop_session",
        "ok": False,
        "reason": "nothing in the desktop session took the request and nothing was moved; "
        "check that the Mac has a logged-in desktop session with the Unimatrix login agent running",
    }


def serve(
    perform: Callable[[str, bool], dict],
    *,
    directory: Optional[Path] = None,
    clock: Callable[[], float] = time.time,
    refused: Optional[Callable[[], bool]] = None,
) -> dict:
    """Claim and perform every live request; return `{"outcome", "ok", "served": [...]}`.

    Claims nothing when this process is itself in a session that cannot start a server (a session start
    over SSH can also run the login agent). An expired or unreadable request is discarded; a lost rename
    means a peer has it. An exception from `perform` is written as an `error` result."""
    if refused is None:
        from coordinator_core.ops.ceremony import detached_spawn

        refused = detached_spawn.desktop_session_refused
    if refused():
        return {
            "outcome": "roll_needs_desktop_session",
            "ok": False,
            "reason": "this session cannot start the new server either; no request was claimed",
            "served": [],
        }
    directory = Path(directory) if directory is not None else requests_dir()
    served: list[dict] = []
    _sweep(directory, clock())
    for request in sorted(directory.glob("*.request")) if directory.is_dir() else []:
        spec = _read_json(request)
        if (
            spec is None
            or not isinstance(spec.get("clone"), str)
            or not isinstance(spec.get("expires_at"), (int, float))
            or clock() > spec["expires_at"]
        ):
            request.unlink(missing_ok=True)
            continue
        request_id = request.stem
        try:
            os.rename(request, directory / f"{request_id}.taken")
        except OSError:
            continue
        try:
            payload = perform(spec["clone"], bool(spec.get("now")))
        except Exception as exc:  # noqa: BLE001 -- the outcome is recorded, never raised at the caller
            payload = {"clone": spec["clone"], "outcome": "error", "ok": False, "reason": f"{type(exc).__name__}: {exc}"}
        payload = {**payload, "performed_by": PERFORMED_BY}
        _write_json(directory / f"{request_id}.result", payload)
        served.append({"id": request_id, "outcome": payload.get("outcome"), "ok": bool(payload.get("ok"))})
    if not served:
        return {"outcome": "no_requests", "ok": True, "served": []}
    return {"outcome": "served", "ok": True, "served": served}


def _sweep(directory: Path, now: float) -> None:
    """Remove `.taken`, `.result` and `.withdrawn` files older than a day."""
    if not directory.is_dir():
        return
    for suffix in ("taken", "result", "withdrawn"):
        for path in directory.glob(f"*.{suffix}"):
            try:
                if now - path.stat().st_mtime > STALE_AGE_SECS:
                    path.unlink(missing_ok=True)
            except OSError:
                continue
