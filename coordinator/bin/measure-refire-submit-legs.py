#!/usr/bin/env python3
"""Measure the per-leg cost of a refire submit through `hooks.submit_engine_ask.evaluate`.

Each run builds a temp git repo holding a halted fixture run (the builder of
`test_submit_engine_ask_halted_refire.py`), then calls `evaluate` once with a refire payload
(`args.sizing` plus `args.resume_run_id`). The emit is stubbed to return a script path, so the real
pre-emit legs run and no run launches. One JSON line per run:
`legs` ({name: ms}), `total_ms`, `process_ms` (the hook's own `time.process_time` delta) and `answer_budget_ms`.
Run: `python coordinator/bin/measure-refire-submit-legs.py [--runs N]`. Exit 0 once N lines printed.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Callable

REPO_ROOT = Path(__file__).resolve().parents[2]

import lib  # noqa: E402,F401 -- bootstraps coordinator/bin/lib onto sys.path
from cc_invoke import ensure_engine_on_path  # noqa: E402

ensure_engine_on_path(__file__)

THREAD_CAP_VARS = (
    "OMP_NUM_THREADS", "MKL_NUM_THREADS", "OPENBLAS_NUM_THREADS", "NUMEXPR_NUM_THREADS", "VECLIB_MAXIMUM_THREADS",
)
THREAD_CAP = "8"
DEFAULT_RUNS = 5
SESSION = "11111111-2222-3333-4444-555555555555"


def _stub_emit(root: Path) -> Callable[[dict, Path], dict]:
    def emit(params: dict, repo: Path) -> dict:
        return {"path": str(root / "emitted.js"), "run_id": "fresh", "fire_args": {}}

    return emit


def _payload(root: Path, sizing_rel: str, run_id: str) -> dict:
    from coordinator_core.hooks import submit_engine_ask as mod

    return {
        "tool_name": "Workflow", "cwd": str(root), "session_id": SESSION, "tool_use_id": "toolu_" + run_id,
        "transcript_path": str(root / "transcript.jsonl"),
        "tool_input": {"name": mod.SUBMIT_WORKFLOW_NAME, "args": {"sizing": sizing_rel, "resume_run_id": run_id}},
    }


def measure_once(parent: Path, tag: str) -> dict:
    """One refire `evaluate` over a fresh halted fixture repo; the row printed for it."""
    from coordinator_core.hooks import submit_engine_ask as mod
    from coordinator_core.hooks.tests.test_submit_engine_ask_halted_refire import _halted_repo

    prior_session = os.environ.get("COORDINATOR_SESSION_ID")
    os.environ["COORDINATOR_SESSION_ID"] = SESSION  # the fixture binds its halted run to this session, so the refire is its own
    try:
        return _measure(mod, parent, tag, _halted_repo)
    finally:
        if prior_session is None:
            os.environ.pop("COORDINATOR_SESSION_ID", None)
        else:
            os.environ["COORDINATOR_SESSION_ID"] = prior_session


def _measure(mod: Any, parent: Path, tag: str, build: Callable[[Path, str], Any]) -> dict:
    halted = build(parent, tag)
    seen: list = []
    real_note = mod._note_leg

    def note(name: str, started: float) -> None:
        real_note(name, started)
        call = mod._CALL.get()
        if call is not None:
            seen[:] = list(call["legs"])

    setattr(mod, "_note_leg", note)
    cpu0 = time.process_time()
    wall0 = time.monotonic()
    try:
        envelope = mod.evaluate(_payload(halted.repo, halted.sizing_rel, halted.halted_run), emit=_stub_emit(halted.repo))
    finally:
        total_ms = (time.monotonic() - wall0) * 1000.0
        process_ms = (time.process_time() - cpu0) * 1000.0
        setattr(mod, "_note_leg", real_note)
    legs: dict = {}
    for name, ms in seen:
        legs[name] = legs.get(name, 0) + ms
    decision = (envelope.get("hookSpecificOutput") or {}).get("permissionDecision")
    return {
        "legs": legs, "total_ms": round(total_ms, 1), "process_ms": round(process_ms, 1),
        "answer_budget_ms": int(mod._caller_budget_s() * mod._ANSWER_SHARE * 1000), "decision": decision,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--runs", type=int, default=DEFAULT_RUNS)
    args = parser.parse_args(argv)
    for var in THREAD_CAP_VARS:
        os.environ.setdefault(var, THREAD_CAP)
    from coordinator_core.benchmarks import declare_benchmark_origin, fixture_settings_home

    declare_benchmark_origin()
    with contextlib.ExitStack() as stack:
        from coordinator_core.temp_layout import managed_tempdir  # noqa: PLC0415

        parent = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="refire-legs-", dir=managed_tempdir(), ignore_cleanup_errors=True)))
        stack.enter_context(fixture_settings_home(parent))
        for index in range(args.runs):
            row = measure_once(parent / f"run{index}", f"legs{index:02d}")
            print(json.dumps(row), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
