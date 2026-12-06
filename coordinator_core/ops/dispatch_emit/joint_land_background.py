"""The detached worker of a background joint ``dispatch.land_run``: lands the cycle and writes the receipt.

Worker CLI: ``python <this file> --repo-root <root> --joint <id> <id> ...``; exit 0 landed, 1 refused.
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path
from typing import Callable, Optional, Sequence

MAX_ROUNDS = 3
LEG_WAIT_S = 3600.0
LEG_POLL_S = 2.0


def _wait_for_leg(root: Path, ids: list, sleep: Callable[[float], None], clock: Callable[[], float]) -> bool:
    """Block until no joint test leg holds the in-flight marker; False when it still does at the deadline."""
    from coordinator_core.ops.dispatch_emit import joint_leg_verdict

    deadline = clock() + LEG_WAIT_S
    while joint_leg_verdict.inflight_held(root, ids):
        if clock() >= deadline:
            return False
        sleep(LEG_POLL_S)
    return True


def settle(
    root: Path, ids: list, sleep: Callable[[float], None] = time.sleep, clock: Callable[[], float] = time.monotonic,
) -> dict:
    """The terminal ``land_now`` reply of the cycle `ids`. An ``awaiting`` reply (the detached test leg is not
    recorded yet) is waited out and the landing re-asked, so a recorded fresh verdict is reused and the leg never
    re-runs here; a leg that never settles in ``MAX_ROUNDS`` asks refuses ``joint-inconclusive``."""
    from coordinator_core.ops.dispatch_emit import halted_hold_release, land_run_joint

    reply: dict = {}
    for _ in range(MAX_ROUNDS):
        with halted_hold_release.release_scope():
            reply = land_run_joint.land_now(root, root, {"joint": ids})
        if not reply.get("awaiting"):
            return reply
        if not _wait_for_leg(root, ids, sleep, clock):
            break
    return land_run_joint._refuse(
        "joint test leg did not settle; nothing landed", land_run_joint.REFUSED_LEG_INCONCLUSIVE, joint=ids,
    )


def _receipt_fields(root: Path, ids: list, reply: dict) -> dict:
    from coordinator_core.ops.dispatch_emit import joint_land_receipt as jlr, land_run_joint

    if reply.get("committed") or reply.get("nothing_to_commit"):
        keep = ("landed", "partial", "paths", "composed", "advisory", "error", "incomplete_reasons", "nothing_to_commit")
        return {"status": jlr.LANDED, "sha": reply.get("sha"), **{k: reply[k] for k in keep if reply.get(k)}}
    key, _refusal = land_run_joint.current_leg_key(root, ids)
    return {
        "status": jlr.REFUSED, "reason": str(reply.get("error") or "joint land refused"),
        "refused": reply.get("refused") or land_run_joint.REFUSED_LAND_WORKER, "leg_key": key,
    }


def run(
    root: Path, ids: Sequence[str], sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> dict:
    """Claim the receipt as ``running``, land the cycle and write ``landed`` (with ``sha``) or ``refused`` (with
    ``reason``); returns the receipt. The marker is released last, whatever happens."""
    from coordinator_core.git.call_io_scope import call_io_scope
    from coordinator_core.git.git_state import index_read_cache_scope
    from coordinator_core.ops.dispatch_emit import joint_land_receipt as jlr, land_run_joint

    ids = sorted(dict.fromkeys(ids))
    jlr.record_worker_pid(root, ids)
    try:
        try:
            with call_io_scope(), index_read_cache_scope():
                fields = _receipt_fields(root, ids, settle(root, ids, sleep, clock))
        except Exception as exc:  # noqa: BLE001 -- a worker that dies unrecorded leaves the receipt running forever
            fields = {"status": jlr.REFUSED, "reason": f"{type(exc).__name__}: {exc}", "refused": land_run_joint.REFUSED_LAND_WORKER}
        return jlr.update(root, ids, **fields)
    finally:
        jlr.release(root, ids)


def main(argv: Optional[Sequence[str]] = None) -> int:
    """Worker entry; exit 0 when the receipt ends ``landed``, 1 otherwise."""
    parser = argparse.ArgumentParser(prog="joint_land_background")
    parser.add_argument("--repo-root", default=".")
    parser.add_argument("--joint", nargs="+", required=True)
    args = parser.parse_args(list(sys.argv[1:] if argv is None else argv))
    receipt = run(Path(args.repo_root).resolve(), args.joint)
    print(f"joint land: {receipt.get('status')}")
    return 0 if receipt.get("status") == "landed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
