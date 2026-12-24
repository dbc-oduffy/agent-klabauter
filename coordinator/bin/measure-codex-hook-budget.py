#!/usr/bin/env python3
"""Measure the per-leg budget of the Codex hook path and report the installed hook entries.

Prints one `installed` JSON line (every Codex `hooks.json` entry: event, matcher, argv, timeout_s;
`over_3s_budget` marks timeout_s <= 3), then per run one `warm` and one `cold` JSON line with legs
`registration_ms`, `transport_ms`, `handler_ms` (plus `engine_wait_ms`, `answer_budget_ms`).
cold = a fresh interpreter doing one `submit_engine_ask.evaluate` (registration = import of the hook
module, transport = spawn and teardown around it, handler = `evaluate` with the emit stubbed);
warm = a repeat `evaluate` in an already-loaded process (registration = re-import, transport = JSON
round trip of payload and envelope, handler = `evaluate`). The installed hooks are never executed.
Output is also written under `paths.scratch_root`; an unset key is a typed refusal (exit 2).
Run: `python coordinator/bin/measure-codex-hook-budget.py [--runs N]`. Exit 0 once N runs printed.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Callable

INSTALL_CLASS = False  # read-only measurement; see door_install.declared_install_class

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
HOOK_BUDGET_S = 3
SCRATCH_KEY = "paths.scratch_root"
CHILD_TIMEOUT_S = 120
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _python() -> str:
    """A console python for a child process (lib/python_interp), never a forwarder exe."""
    import os

    lib_dir = os.path.join(os.path.dirname(os.path.abspath(__file__)), "lib")
    if lib_dir not in sys.path:
        sys.path.append(lib_dir)
    from python_interp import resolve_console_python

    return resolve_console_python() or sys.executable


class ScratchRootUnset(Exception):
    """`paths.scratch_root` is neither pinned nor configured; the typed refusal naming the key."""


def scratch_output_dir() -> Path:
    """The output root under the settings scratch key; raises `ScratchRootUnset` when the key has no value."""
    from coordinator_core import run_scratch

    value = os.environ.get(run_scratch.SCRATCH_PIN_ENV) or run_scratch.configured(SCRATCH_KEY)
    if not value:
        raise ScratchRootUnset(f"settings key {SCRATCH_KEY} is unset; set it (or {run_scratch.SCRATCH_PIN_ENV}) to take this measurement")
    return Path(value) / "codex-hook-budget"


def installed_entries() -> dict:
    """Every entry of the installed Codex hooks.json: event, matcher, argv, timeout_s; path from the host planner."""
    from coordinator_core.install import host_targets

    hooks_path = host_targets.plan(host_targets.HOST_CODEX).hooks_path
    result: dict = {"kind": "installed", "hooks_path": str(hooks_path), "entries": []}
    if not hooks_path.is_file():
        result["note"] = "hooks.json not found"
        return result
    try:
        document = json.loads(hooks_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        result["note"] = f"hooks.json unreadable: {exc}"
        return result
    import shlex

    for event, groups in (document.get("hooks") or {}).items():
        for group in groups or []:
            for hook in group.get("hooks") or []:
                command = hook.get("command", "")
                try:
                    argv = shlex.split(command, posix=True)
                except ValueError:
                    argv = [command]
                timeout = hook.get("timeout")
                result["entries"].append({
                    "event": event, "matcher": group.get("matcher"), "argv": argv, "timeout_s": timeout,
                    "over_3s_budget": isinstance(timeout, (int, float)) and timeout <= HOOK_BUDGET_S,
                })
    return result


def _stub_emit(root: Path) -> Callable[[dict, Path], dict]:
    def emit(params: dict, repo: Path) -> dict:
        return {"path": str(root / "emitted.js"), "run_id": "fresh", "fire_args": {}}

    return emit


def _payload(root: Path, sizing_rel: str, run_id: str, mod: Any) -> dict:
    return {
        "tool_name": "Workflow", "cwd": str(root), "session_id": SESSION, "tool_use_id": "toolu_" + run_id,
        "transcript_path": str(root / "transcript.jsonl"),
        "tool_input": {"name": mod.SUBMIT_WORKFLOW_NAME, "args": {"sizing": sizing_rel}},
    }


def _plain_repo(root: Path, tag: str) -> Any:
    """A foreign git repo holding a committed plan and sizing and no halted run, so a submit takes the plain emit path."""
    import types

    import yaml
    from coordinator_core.hooks.tests import test_submit_engine_ask_halted_refire as fx

    repo = root / f"foreign-{tag}"
    repo.mkdir(parents=True)
    sizing_rel = f"state/sizings/2026-10-28-{tag}.yaml"
    plan_rel = f"docs/plans/2026-10-28-{tag}.md"
    fx._git(repo, "init", "-q")
    fx._git(repo, "config", "user.email", "t@t.example")
    fx._git(repo, "config", "user.name", "t")
    fx._plan(repo, plan_rel)
    doc = {
        "schema": "sizing-object", "name": f"budget {tag}", "intent": "measure the hook budget",
        "estimate": {"tshirt": "S", "provisional": True}, "route": "spec-dispatch", "detents": [],
        "fork": None, "xl_exit": None, "status": "sized", "plan": plan_rel,
        "premise": {"provenance": "not-applicable", "evidence": "fixture"},
        "deliverable_id": f"dlv-{tag}-abc123", "interaction_mode": "pm",
        "exit_criterion": {"statement": "done", "accepted": fx._ACCEPTED},
        "requirement_register": fx._REGISTER,
    }
    (repo / sizing_rel).parent.mkdir(parents=True, exist_ok=True)
    (repo / sizing_rel).write_text(yaml.safe_dump(doc), encoding="utf-8", newline="\n")
    fx._git(repo, "add", "-A")
    fx._git(repo, "commit", "-q", "-m", "base")
    return types.SimpleNamespace(repo=repo, sizing_rel=sizing_rel, halted_run=tag)


def _evaluate_ms(mod: Any, halted: Any) -> tuple[float, dict]:
    payload = _payload(halted.repo, halted.sizing_rel, halted.halted_run, mod)
    started = time.monotonic()
    envelope = mod.evaluate(payload, emit=_stub_emit(halted.repo))
    return (time.monotonic() - started) * 1000.0, envelope


def _wait_budget(mod: Any) -> dict:
    return {
        "engine_wait_ms": round(mod._engine_wait_s() * 1000.0, 1),
        "answer_budget_ms": int(mod._caller_budget_s() * mod._ANSWER_SHARE * 1000),
    }


def child_cold(parent: Path, tag: str) -> dict:
    """In a fresh interpreter: time the hook-module import and one `evaluate`; the row the parent completes."""
    wall0 = time.monotonic()
    import_started = time.monotonic()
    from coordinator_core.hooks import submit_engine_ask as mod

    registration_ms = (time.monotonic() - import_started) * 1000.0
    os.environ["COORDINATOR_SESSION_ID"] = SESSION
    halted = _plain_repo(parent, tag)
    handler_ms, envelope = _evaluate_ms(mod, halted)
    row = {
        "registration_ms": round(registration_ms, 1), "handler_ms": round(handler_ms, 1),
        "child_wall_ms": round((time.monotonic() - wall0) * 1000.0, 1),
        "decision": (envelope.get("hookSpecificOutput") or {}).get("permissionDecision"),
    }
    row.update(_wait_budget(mod))
    return row


def measure_cold(parent: Path, tag: str) -> dict:
    """One cold run: spawn a fresh interpreter on `--child-cold`; transport = spawn wall minus the child's own wall."""
    started = time.monotonic()
    try:
        proc = subprocess.run(
            [_python(), str(Path(__file__).resolve()), "--child-cold", str(parent), tag],
            capture_output=True, text=True, timeout=CHILD_TIMEOUT_S, creationflags=NO_WINDOW,
        )
    except subprocess.TimeoutExpired:
        return {"mode": "cold", "error": f"child exceeded {CHILD_TIMEOUT_S}s"}
    spawn_wall_ms = (time.monotonic() - started) * 1000.0
    lines = [line for line in proc.stdout.splitlines() if line.startswith("{")]
    if proc.returncode != 0 or not lines:
        return {"mode": "cold", "error": f"child exit {proc.returncode}", "stderr_tail": proc.stderr[-400:]}
    child = json.loads(lines[-1])
    return {
        "mode": "cold",
        "legs": {
            "registration_ms": child["registration_ms"],
            "transport_ms": round(max(0.0, spawn_wall_ms - child["child_wall_ms"]), 1),
            "handler_ms": child["handler_ms"],
        },
        "engine_wait_ms": child["engine_wait_ms"], "answer_budget_ms": child["answer_budget_ms"],
        "decision": child["decision"], "total_ms": round(spawn_wall_ms, 1),
    }


def measure_warm(parent: Path, tag: str) -> dict:
    """One warm run: the module is already loaded and `evaluate` has run once; transport is the JSON round trip."""
    import importlib

    from coordinator_core.hooks import submit_engine_ask as mod
    prior = os.environ.get("COORDINATOR_SESSION_ID")
    os.environ["COORDINATOR_SESSION_ID"] = SESSION
    try:
        halted = _plain_repo(parent, tag)
        _evaluate_ms(mod, halted)
        reimport_started = time.monotonic()
        importlib.import_module(mod.__name__)
        registration_ms = (time.monotonic() - reimport_started) * 1000.0
        payload = _payload(halted.repo, halted.sizing_rel, halted.halted_run, mod)
        transport_started = time.monotonic()
        wire = json.loads(json.dumps(payload))
        envelope_wire_ms = (time.monotonic() - transport_started) * 1000.0
        handler_started = time.monotonic()
        envelope = mod.evaluate(wire, emit=_stub_emit(halted.repo))
        handler_ms = (time.monotonic() - handler_started) * 1000.0
        back_started = time.monotonic()
        json.loads(json.dumps(envelope))
        transport_ms = envelope_wire_ms + (time.monotonic() - back_started) * 1000.0
    finally:
        if prior is None:
            os.environ.pop("COORDINATOR_SESSION_ID", None)
        else:
            os.environ["COORDINATOR_SESSION_ID"] = prior
    row = {
        "mode": "warm",
        "legs": {
            "registration_ms": round(registration_ms, 3), "transport_ms": round(transport_ms, 3),
            "handler_ms": round(handler_ms, 1),
        },
        "decision": (envelope.get("hookSpecificOutput") or {}).get("permissionDecision"),
        "total_ms": round(registration_ms + transport_ms + handler_ms, 1),
    }
    row.update(_wait_budget(mod))
    return row


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--runs", type=int, default=DEFAULT_RUNS)
    parser.add_argument("--child-cold", nargs=2, metavar=("PARENT", "TAG"), help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    for var in THREAD_CAP_VARS:
        os.environ.setdefault(var, THREAD_CAP)
    if args.child_cold:
        print(json.dumps(child_cold(Path(args.child_cold[0]), args.child_cold[1])), flush=True)
        return 0
    try:
        out_dir = scratch_output_dir()
    except ScratchRootUnset as exc:
        print(json.dumps({"error": "scratch-root-unset", "key": SCRATCH_KEY, "message": str(exc)}), file=sys.stderr)
        return 2
    from coordinator_core.benchmarks import declare_benchmark_origin, fixture_settings_home

    declare_benchmark_origin()
    lines: list[str] = []

    def emit(row: dict) -> None:
        text = json.dumps(row)
        lines.append(text)
        print(text, flush=True)

    emit(installed_entries())
    with contextlib.ExitStack() as stack:
        from coordinator_core.temp_layout import managed_tempdir  # noqa: PLC0415

        parent = Path(stack.enter_context(tempfile.TemporaryDirectory(prefix="codex-hook-budget-", dir=managed_tempdir(), ignore_cleanup_errors=True)))
        stack.enter_context(fixture_settings_home(parent))
        for index in range(args.runs):
            emit(measure_cold(parent / f"cold{index}", f"cold{index:02d}"))
            emit(measure_warm(parent / f"warm{index}", f"warm{index:02d}"))
    try:
        from coordinator_core.run_scratch import ensure_root_entry  # noqa: PLC0415

        ensure_root_entry(out_dir, "measure-codex-hook-budget")
        (out_dir / f"run-{int(time.time())}.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
    except OSError as exc:
        print(json.dumps({"warning": f"scratch output not written: {exc}"}), file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
