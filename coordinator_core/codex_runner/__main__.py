"""codex_runner worker: `python -m coordinator_core.codex_runner <run_dir>`.

Spawned detached by `codex_runner.start`. Reads `<run_dir>/request.json`, runs review or
execute, and writes `<run_dir>/result.json` atomically. The codex pid exists only once the
mode function has spawned codex, so the roster record is written from its `on_spawn`
callback and removed in `finally`.
"""
from __future__ import annotations

import importlib
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Optional

from coordinator_core.codex_runner.contract import (
    STATUS_FAILED,
    STATUS_OK,
    ModeRun,
    RunRequest,
    RunResult,
)

REQUEST_FILENAME = "request.json"
RESULT_FILENAME = "result.json"


def _mode_run(mode: str) -> ModeRun:
    """Resolve review.run / execute.run / agy.review_run / grok.review_run lazily so importing this module needs none."""
    if mode == "agy-review":
        return importlib.import_module("coordinator_core.codex_runner.agy").review_run
    if mode == "grok-review":
        return importlib.import_module("coordinator_core.codex_runner.grok").review_run
    if mode == "named-review":
        return importlib.import_module("coordinator_core.codex_runner.named_review").run
    return importlib.import_module(f"coordinator_core.codex_runner.{mode}").run


def _write_result(run_dir: Path, result: RunResult) -> None:
    final = run_dir / RESULT_FILENAME
    tmp = run_dir / f"{RESULT_FILENAME}.{os.getpid()}.tmp"
    tmp.write_text(json.dumps(result.to_dict()), encoding="utf-8")
    os.replace(tmp, final)


def run_worker(run_dir: Path) -> RunResult:
    """Run the request in `run_dir` to completion and persist the result; never raises."""
    from coordinator_core.codex_runner import roster

    run_id = run_dir.name
    codex_pids: List[int] = []
    req: Optional[RunRequest] = None
    started_at = datetime.now(timezone.utc).isoformat()
    try:
        req = RunRequest.from_dict(json.loads((run_dir / REQUEST_FILENAME).read_text(encoding="utf-8")))
        request = req

        def on_spawn(pid: int) -> None:
            codex_pids.append(pid)
            parent = request.parent_session_id
            if parent is None and request.assignment:
                parent = request.assignment.get("session_id")
            # Default provider stays implicit: write_record already defaults to codex.
            extra = () if request.serving_provider == "codex" else (request.serving_provider,)
            roster.write_record(pid, run_id, request.mode, request.repo_root, parent, *extra)

        result = _mode_run(req.mode)(req, run_dir, on_spawn)
    except BaseException as exc:  # noqa: BLE001 -- the worker must always leave a result
        result = RunResult(
            run_id=run_id,
            status=STATUS_FAILED,
            codex_pid=codex_pids[0] if codex_pids else None,
            error=f"{type(exc).__name__}: {exc}",
        )
    finally:
        for pid in codex_pids:
            try:
                roster.remove_record(pid)
            except OSError:
                pass
    if req is not None and req.mode == "named-review" and result.status == STATUS_OK and result.verdict:
        _attest_named_review(req, run_id, result, started_at)
    _write_result(run_dir, result)
    return result


def _review_body(result: RunResult) -> str:
    lines = [f"Verdict: {result.verdict}"]
    for finding in result.findings:
        lines.append("- " + "; ".join(f"{k}: {v}" for k, v in finding.items()))
    return "\n".join(lines)


def _attest_named_review(req: RunRequest, run_id: str, result: RunResult, started_at: str) -> None:
    """Write the close-gate receipt for a finished named review; a failure is logged, never the run's result.

    The parent session is `req.parent_session_id`: no parent, no receipt.
    """
    if not req.parent_session_id:
        return
    try:
        from coordinator_core.subagent_sandbox.dispatch_attestation import attest_dispatch

        path = attest_dispatch(
            req.repo_root,
            session_id=req.parent_session_id,
            agent_id=run_id,
            agent_type=req.agent_type or "",
            started_at=started_at,
            finished_at=datetime.now(timezone.utc).isoformat(),
            body=_review_body(result),
        )
        if path is None:
            sys.stderr.write(f"codex_runner: no review receipt written for {run_id} ({req.agent_type})\n")
    except Exception as exc:  # noqa: BLE001 -- attestation must never change the run's result
        sys.stderr.write(f"codex_runner: review attestation failed for {run_id}: {type(exc).__name__}: {exc}\n")


def main(argv: Optional[List[str]] = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 1:
        sys.stderr.write("usage: python -m coordinator_core.codex_runner <run_dir>\n")
        return 2
    run_worker(Path(args[0]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
