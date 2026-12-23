"""Falsifier for the Codex status hot path: records read, warm cpu and spawns of one status read.

Drives the real caller `coordinator_core.codex_status.hook.current_workflow` ->
`SessionStatusStore().read(sid)` over a fixture fire registry built under the settings-home key
`paths.scratch_root`, removed on exit. `--live-session <sid>` reads the caller's own registry instead.

    python -m coordinator_core.tui_status.status_read_scale --unrelated 0,1000,5000
"""
from __future__ import annotations

import argparse
import contextlib
import inspect
import json
import os
import shutil
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any
from unittest import mock
from uuid import uuid4

SCRATCH_ROOT_KEY = "paths.scratch_root"
SCENARIOS = ("bound_active", "bound_terminal", "unbound_quiet", "two_active", "same_name_replace")
REPLACE_TRIALS = 32
_GENERATION = "scale-generation"
_SPAWN_NAMES = ("posix_spawn", "posix_spawnp", "spawnl", "spawnle", "spawnlp", "spawnlpe",
                "spawnv", "spawnve", "spawnvp", "spawnvpe", "system")


class _Counter:
    """Counts fire-record reads and process spawns inside one `with` block."""

    def __init__(self) -> None:
        self.reads = 0
        self.spawns = 0

    @contextlib.contextmanager
    def watching(self) -> Iterator[None]:
        from coordinator_core.ops.workflow_fire import fire

        real_read = fire._read_record
        real_popen = subprocess.Popen

        def read(path: Path) -> dict | None:
            self.reads += 1
            return real_read(path)

        class CountingPopen(real_popen):
            def __init__(inner, *args: Any, **kwargs: Any) -> None:
                self.spawns += 1
                super().__init__(*args, **kwargs)

        def counting(real: Callable[..., Any]) -> Callable[..., Any]:
            def wrapper(*args: Any, **kwargs: Any) -> Any:
                self.spawns += 1
                return real(*args, **kwargs)
            return wrapper

        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.object(fire, "_read_record", read))
            stack.enter_context(mock.patch.object(subprocess, "Popen", CountingPopen))
            for name in _SPAWN_NAMES:
                if hasattr(os, name):
                    stack.enter_context(mock.patch.object(os, name, counting(getattr(os, name))))
            yield


def _measure_read(sid: str) -> dict:
    """Warm second read of `current_workflow(sid)`: records read, cpu ms, spawns and the run id."""
    from coordinator_core.codex_status.hook import current_workflow
    from coordinator_core.session.core import warm_served_request

    with warm_served_request():
        current_workflow(sid)
        counter = _Counter()
        with counter.watching():
            start = time.process_time()
            run = current_workflow(sid)
            cpu_ms = (time.process_time() - start) * 1000
    return {"records_read": counter.reads, "cpu_ms": round(cpu_ms, 3), "spawns": counter.spawns,
            "run_id": run.get("run_id") if isinstance(run, dict) else None}


def _put_fire(registry: Path, owner_sid: str | None, fire_id: str, run_id: str, started_at: float, state: str) -> None:
    record = {"fire_id": fire_id, "executor": "headless", "state": state, "run_id": run_id,
              "started_at": started_at, "caller_session_id": owner_sid, "registration_generation": _GENERATION}
    if state == "exited":
        record.update(outcome="clean", exit_code=0)
    (registry / f"{fire_id}.json").write_text(json.dumps(record), encoding="utf-8")


def _populate_unrelated(registry: Path, count: int) -> None:
    strangers = [str(uuid4()) for _ in range(8)]
    for index in range(count):
        _put_fire(registry, strangers[index % len(strangers)], f"u-{index:06d}", f"run-u-{index:06d}", 1.0 + index, "exited")


@contextlib.contextmanager
def _fixture_world(base: Path, sid: str, unrelated: int) -> Iterator[tuple[Path, Path]]:
    """A scratch repo whose fire registry, status directory and native registration are the fixture's."""
    from coordinator_core.ops.workflow_fire import fire
    from coordinator_core.session import host_session_registry
    from coordinator_core.tui_status import session_status

    repo = base / "repo"
    registry = repo / "fires"
    registry.mkdir(parents=True)
    _populate_unrelated(registry, unrelated)
    row = {"observed_at": 1.0, "registration_generation": _GENERATION, "name": "scale-owner",
           "address_version": 1, "cwd": str(repo), "pid": os.getpid(), "start_epoch": 1}
    with contextlib.ExitStack() as stack:
        stack.enter_context(mock.patch.object(fire, "_registry_dir", lambda *a: registry))
        stack.enter_context(mock.patch.object(host_session_registry, "lookup", lambda s: dict(row) if s == sid else None))
        stack.enter_context(mock.patch.object(session_status, "settings_home", lambda: base / "settings"))
        yield repo, registry


def _replace_trials(sid: str, repo: Path, registry: Path) -> dict:
    """Swap the owner receipt by `os.replace` onto its own name (no index write), reading after each swap.

    invariant: `records_read` and `spawns` are totals over all trials; `cpu_ms` is the per-read median."""
    staging = repo / "staging"
    staging.mkdir()
    cpu: list[float] = []
    records = spawns = correct = 0
    expected = run_id = None
    for trial in range(REPLACE_TRIALS):
        expected = f"run-replace-{trial:02d}"
        _put_fire(staging, sid, "f-own", expected, 5e8 + trial, "exited")
        os.replace(staging / "f-own.json", registry / "f-own.json")
        row = _measure_read(sid)
        cpu.append(row["cpu_ms"])
        records += row["records_read"]
        spawns += row["spawns"]
        run_id = row["run_id"]
        correct += run_id == expected
    cpu.sort()
    return {"records_read": records, "cpu_ms": cpu[len(cpu) // 2], "cpu_ms_max": cpu[-1], "spawns": spawns,
            "run_id": run_id, "expected_run_id": expected, "correct_trials": correct, "trials": REPLACE_TRIALS}


def _scenario(name: str, base: Path, unrelated: int) -> dict:
    from coordinator_core.tui_status.session_status import SessionOwner, SessionStatusStore

    sid = str(uuid4())
    with _fixture_world(base, sid, unrelated) as (repo, registry):
        expected = "run-own"
        if name == "bound_active":
            _put_fire(registry, sid, "f-own", "run-own", 5e8, "running")
        elif name in ("bound_terminal", "unbound_quiet", "same_name_replace"):
            _put_fire(registry, sid, "f-own", "run-own", 5e8, "exited")
        else:
            _put_fire(registry, sid, "f-old", "run-old", 5e8, "running")
            _put_fire(registry, sid, "f-new", "run-new", 5e8 + 1, "exited")
            expected = "run-old"
        if name.startswith("bound_"):
            owner = SessionOwner(sid, _GENERATION, "scale-owner", repo, 1.0)
            store = SessionStatusStore(base / "settings" / "session-status", resolve_owner=lambda s: owner)
            extra = {"fire_id": "f-own"} if "fire_id" in inspect.signature(store.bind_run).parameters else {}
            store.bind_run(owner, repo, "run-own", **extra)
        if name == "same_name_replace":
            result = _replace_trials(sid, repo, registry)
        else:
            result = {"expected_run_id": expected, **_measure_read(sid)}
    return {"scenario": name, "unrelated": unrelated, **result}


def measure(unrelated: int, scratch_base: Path | None = None) -> list[dict]:
    """One result per scenario at `unrelated` unrelated records; the fixture is deleted before returning.

    Raises `SettingsKeyMissing` naming `paths.scratch_root` when the key is unset and no base is given."""
    from coordinator_core import machine_resolver, run_scratch

    root = scratch_base if scratch_base is not None else Path(machine_resolver.require_key(SCRATCH_ROOT_KEY))
    root.mkdir(parents=True, exist_ok=True)
    results = []
    for name in SCENARIOS:
        base = run_scratch.ensure_root_entry(
            root / f"status-read-scale-{os.getpid()}-{uuid4().hex[:12]}", "tui_status.status_read_scale", process_bound=True
        )
        try:
            results.append(_scenario(name, base, unrelated))
        finally:
            shutil.rmtree(base, ignore_errors=True)
    return results


def measure_live(session_id: str) -> dict:
    """The caller's real registry read through `current_workflow`; same fields as a scenario."""
    return {"scenario": "live", "session_id": session_id, **_measure_read(session_id)}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="status_read_scale", description=__doc__.splitlines()[0])
    parser.add_argument("--unrelated", default="0,1000,5000", help="comma list of unrelated record counts")
    parser.add_argument("--live-session", help="read this session's real registry instead of a fixture")
    args = parser.parse_args(argv)
    from coordinator_core import machine_resolver

    if args.live_session:
        print(json.dumps(measure_live(args.live_session)))
        return 0
    try:
        sizes = [int(part) for part in args.unrelated.split(",") if part.strip()]
        for size in sizes:
            for row in measure(size):
                print(json.dumps(row))
    except machine_resolver.SettingsKeyMissing as exc:
        print(f"status_read_scale: refused: {exc}", file=sys.stderr)
        return 2
    except ValueError as exc:
        print(f"status_read_scale: bad --unrelated: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
