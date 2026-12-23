"""Warm `dispatch.test_leg` reply budget: what the call costs in engine process time before it replies.

Builds a scratch run dir (under the settings-home `paths.scratch_root`) holding a `manifest.json` whose
`declared_test_targets` names a real test module of this repo, then drives `dispatch.test_leg` once through the
engine's per-call entry (`ipc.dispatch_message`, the path every warm call takes). Reports the reply status,
engine process ms (`time.process_time`, never wall clock; `wall_ms` is context only) and the receipt path when
the reply names one. The bar is `BAR_MS` process time with status `test-leg-started` (DR-344); a reply that
measures the leg inside the call reports the base shape. `measure()` is the entry a pin test drives.

Run: `python coordinator_core/benchmarks/test_leg_warm_reply_budget.py [--enforce-bar]`. The scratch run dir is
removed; a job the reply started is awaited (bounded) before the removal.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
import uuid
from pathlib import Path
from typing import Callable, Optional

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

#: The reply bar (DR-344): engine process ms before the call replies `test-leg-started`.
BAR_MS = 500.0
SCRATCH_KEY = "paths.scratch_root"
STARTED_STATUS = "test-leg-started"
TARGET = "coordinator_core/ops/tests/test_test_leg_job.py"
#: Longest the bench waits for a job the reply started before it removes the scratch dir.
JOB_WAIT_CAP_S = 180.0
_SESSION_ID = "11111111-2222-3333-4444-555555555555"


class ScratchKeyMissing(RuntimeError):
    """The settings-home scratch key resolves to nothing; the message names the key."""


def scratch_root() -> Path:
    """The settings-home scratch root; raises `ScratchKeyMissing` naming `SCRATCH_KEY` when unset."""
    from coordinator_core import machine_resolver

    raw = machine_resolver.registry_get(SCRATCH_KEY)
    if not raw:
        raise ScratchKeyMissing(f"settings-home key {SCRATCH_KEY!r} is not set; the bench needs a scratch root")
    return Path(raw)


def within_bar(result: dict) -> bool:
    """True when the reply is `test-leg-started` under `BAR_MS` engine process time."""
    return result.get("status") == STARTED_STATUS and result.get("process_ms", BAR_MS) < BAR_MS


def _status_of(envelope: dict) -> "tuple[str, dict]":
    error = envelope.get("error")
    if isinstance(error, dict):
        return f"error: {str(error.get('message', error.get('code')))[:160]}", {}
    reply = envelope.get("result")
    reply = reply if isinstance(reply, dict) else {}
    return str(reply.get("status") or reply.get("verdict") or "other"), reply


def _real_dispatch(root: Path, params: dict) -> dict:
    from coordinator_core import ipc

    ipc.allow_unstamped_dispatch()
    os.environ["COORDINATOR_SESSION_ID"] = _SESSION_ID
    os.environ.pop("DELIVERABLE_ID", None)
    msg = {"jsonrpc": "2.0", "id": 1, "method": "dispatch.test_leg", "params": params, ipc._ORIGIN_WORKTREE_FIELD: str(root)}
    return asyncio.run(ipc.dispatch_message(msg))


def _await_job(reply: dict) -> None:
    pid = reply.get("pid")
    if not isinstance(pid, int):
        receipt = reply.get("receipt") if isinstance(reply.get("receipt"), dict) else {}
        pid = receipt.get("pid")
    if not isinstance(pid, int) and isinstance(reply.get("receipt_path"), str):
        try:
            held = json.loads(Path(reply["receipt_path"]).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            held = {}
        pid = held.get("pid") if isinstance(held, dict) else None
    if not isinstance(pid, int):
        return
    from coordinator_core.ops import test_leg_remote

    deadline = time.monotonic() + JOB_WAIT_CAP_S
    while test_leg_remote._alive(pid) and time.monotonic() < deadline:
        time.sleep(1.0)


def measure(scratch: Optional[Path] = None, dispatch: Optional[Callable[[Path, dict], dict]] = None) -> dict:
    """Drive one `dispatch.test_leg` call on a fresh scratch run: ``{status, process_ms, wall_ms, receipt, reply_keys}``.

    `scratch` defaults to the settings-home scratch root (`ScratchKeyMissing` when unset); `dispatch` replaces the
    engine entry in a pin test."""
    from coordinator_core.benchmarks import declare_benchmark_origin
    from coordinator_core.benchmarks.isolated_clone import rmtree_or_raise
    from coordinator_core import run_scratch
    from coordinator_core.git.run import run_git

    parent = scratch if scratch is not None else scratch_root()
    declare_benchmark_origin()
    root = Path(__file__).resolve().parents[2]
    sha = run_git(["rev-parse", "HEAD"], cwd=str(root)).stdout.strip()
    tag = uuid.uuid4().hex[:8]
    run_dir = parent / f"test-leg-warm-reply-{tag}"
    run_scratch.ensure_root_entry(run_dir, "benchmarks.test_leg_warm_reply_budget", process_bound=True)
    reply: dict = {}
    try:
        manifest = run_dir / "manifest.json"
        manifest.write_text(
            json.dumps({"run_id": "bad/run-id", "plan_id": f"pln-bench-test-leg-{tag}", "declared_test_targets": [TARGET]}),
            encoding="utf-8", newline="\n",
        )
        params = {"plan_path": str(manifest), "run_base_sha": sha}
        start, wall = time.process_time(), time.perf_counter()
        envelope = (dispatch or _real_dispatch)(root, params)
        process_ms = (time.process_time() - start) * 1000.0
        wall_ms = (time.perf_counter() - wall) * 1000.0
        status, reply = _status_of(envelope)
        sidecar = reply.get("sidecar_path")
        if isinstance(sidecar, str):
            (root / sidecar).unlink(missing_ok=True)
        _await_job(reply)
    finally:
        rmtree_or_raise(run_dir, label="test-leg-warm-reply")
    return {
        "status": status,
        "process_ms": round(process_ms, 1),
        "wall_ms": round(wall_ms, 1),
        "receipt": reply.get("receipt_path"),
        "reply_keys": sorted(reply),
    }


def main(argv: "list | None" = None) -> int:
    parser = argparse.ArgumentParser(prog="test_leg_warm_reply_budget")
    parser.add_argument("--enforce-bar", action="store_true", help=f"exit 1 unless the reply is {STARTED_STATUS} under {BAR_MS:.0f}ms process time")
    args = parser.parse_args(argv)
    try:
        result = measure()
    except ScratchKeyMissing as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2
    print(json.dumps(result, sort_keys=True))
    within = within_bar(result)
    print(f"bar: {STARTED_STATUS} under {BAR_MS:.0f}ms process time -> {'MET' if within else 'NOT MET'}")
    return 1 if args.enforce_bar and not within else 0


if __name__ == "__main__":
    raise SystemExit(main())
