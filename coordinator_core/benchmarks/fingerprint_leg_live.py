"""Fingerprint-leg benchmark: the engine-ask submit hook's `hrr.fingerprint_for_run` call, timed in isolation.

Times the exact call `submit_engine_ask` makes on a halted-run resume (inside `_bounded_call`):
`hrr.fingerprint_for_run(root, rd, sizing_rel, hrr.resolve_fingerprint_plan(root, rd, sizing_rel))`.
`measure(repo)` picks the newest halted run record that holds a `resume.json` and a `halted.json`, resolves its
sizing, and reports `cold_ms` (first call in the process), `warm_ms` (median of five later calls), `git_spawns`
(git processes one warm call starts), per-component ms (`components` warm medians, `cold_components` from the
cold call) and `equal` (the warm result equals a recomputation with every `halt_resume_record` memo cleared).
Wall time, not process time: a spawned git child is the cost the process clock misses.

Run: `python -m coordinator_core.benchmarks.fingerprint_leg_live [--repo ROOT | --fixture] [--json] [--enforce-bar]`.
`--repo` reads the real tree and writes nothing to it; `--fixture` builds a tmp halted run.
Memo convention `clear_memos` honours: a module-level dict/list/set in `halt_resume_record` named `_ENGINE_IDENTITY`
or ending `_MEMO` / `_CACHE`.
"""

from __future__ import annotations

import argparse
import json
import os
import statistics
import sys
import time
from pathlib import Path
from typing import Any, Callable

from coordinator_core.benchmarks import declare_benchmark_origin, fixture_settings_home

#: The submit hook's warm budget (CLAUDE.md § The brightline).
BAR_MS = 500.0
WARM_SAMPLES = 5
#: `hrr` functions `fingerprint_for_run` calls through its module globals, timed one by one.
COMPONENTS = (
    "fingerprint_of",
    "inherited_stop_after",
    "engine_sha",
    "workflow_text_sha256",
    "provider_prompt_sha256",
    "recorded_session_id",
)
_MEMO_SUFFIXES = ("_MEMO", "_CACHE")


class NoHaltedRun(RuntimeError):
    """No run record under the tree holds both a `resume.json` and a `halted.json`."""


def _read_object(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def newest_halted_run(repo: Path) -> tuple[Path, str]:
    """`(record_dir, sizing_rel)` of the newest run dir holding `resume.json` and `halted.json`.

    Searches `ask_contract.RECORD_DIR_ROOT` and `RUN_DIR_ROOT` (the two places `record_dir` resolves to), newest
    `resume.json` first. `sizing_rel` comes from the run's stage record, else the halt marker, else `run.json`.
    Raises NoHaltedRun when no run qualifies."""
    from coordinator_core.ops.dispatch_emit import ask_contract as ac
    from coordinator_core.ops.dispatch_emit.halt_resume_record import RESUME_FILE

    stamped: list[tuple[float, Path]] = []
    for base_rel in dict.fromkeys((ac.RECORD_DIR_ROOT, ac.RUN_DIR_ROOT)):
        try:
            entries = [Path(e.path) for e in os.scandir(Path(repo) / base_rel) if e.is_dir()]
        except OSError:
            continue
        for rd in entries:
            try:
                if not (rd / "halted.json").is_file():
                    continue
                stamped.append((os.stat(rd / RESUME_FILE).st_mtime, rd))
            except OSError:
                continue
    for _, rd in sorted(stamped, key=lambda s: s[0], reverse=True):
        for name in (ac.RUN_STAGE_FILE, "halted.json", "run.json"):
            rel = (_read_object(rd / name) or {}).get("sizing_rel")
            if isinstance(rel, str) and rel:
                return rd, rel
    raise NoHaltedRun(f"no run record with resume.json and halted.json under {repo}")


def clear_memos(hrr: Any) -> None:
    """Empty every in-process memo of `halt_resume_record` (see the module docstring's convention)."""
    for name in list(vars(hrr)):
        value = getattr(hrr, name)
        if (name == "_ENGINE_IDENTITY" or name.endswith(_MEMO_SUFFIXES)) and isinstance(value, (dict, list, set)):
            value.clear()


def _without_engine_sha(fp: dict) -> dict:
    """`engine_sha` names the live tree's engine, which can move between two resolutions; no file memo feeds it."""
    return {k: v for k, v in fp.items() if k != "engine_sha"}


def _is_git(argv: tuple) -> bool:
    return bool(argv) and Path(str(argv[0])).stem.lower() == "git"


class _ComponentClock:
    """Wraps each `COMPONENTS` function on `hrr` so every call adds its wall ms to `samples[name]`."""

    def __init__(self, hrr: Any) -> None:
        self._hrr = hrr
        self.samples: dict[str, float] = {}
        self._real: dict[str, Callable] = {}

    def __enter__(self) -> "_ComponentClock":
        for name in COMPONENTS:
            real = getattr(self._hrr, name)
            self._real[name] = real

            def timed(*a: Any, _real: Callable = real, _name: str = name, **k: Any) -> Any:
                t0 = time.perf_counter()
                try:
                    return _real(*a, **k)
                finally:
                    self.samples[_name] = self.samples.get(_name, 0.0) + (time.perf_counter() - t0) * 1000.0

            setattr(self._hrr, name, timed)
        return self

    def __exit__(self, *exc: object) -> None:
        for name, real in self._real.items():
            setattr(self._hrr, name, real)

    def take(self) -> dict[str, float]:
        taken, self.samples = self.samples, {}
        return {name: round(taken.get(name, 0.0), 3) for name in COMPONENTS}


def measure(repo: Path, record_dir: Path | None = None, sizing_rel: str | None = None) -> dict:
    """Time the hook's fingerprint call on `repo`'s newest halted run (or the given `record_dir` + `sizing_rel`).

    NOT cold when the process already resolved a memo: `cold_ms` is the first call in THIS process, so a caller
    that ran `fingerprint_for_run` earlier gets a warm number there. Reads only; spawns counted, never made."""
    import pytest

    from coordinator_core.benchmarks.spawn_counter import _count_spawns_attributed
    from coordinator_core.ops.dispatch_emit import halt_resume_record as hrr

    root = Path(repo).resolve()
    if record_dir is None or sizing_rel is None:
        record_dir, sizing_rel = newest_halted_run(root)
    rd = Path(record_dir)

    def leg() -> dict:
        return hrr.fingerprint_for_run(root, rd, sizing_rel, hrr.resolve_fingerprint_plan(root, rd, sizing_rel))

    with _ComponentClock(hrr) as clock:
        spawn_mp = pytest.MonkeyPatch()
        try:
            with _count_spawns_attributed(spawn_mp) as cold_spawns:
                t0 = time.perf_counter()
                cold_result = leg()
                cold_ms = (time.perf_counter() - t0) * 1000.0
        finally:
            spawn_mp.undo()
        cold_components = clock.take()
        samples: list[float] = []
        component_samples: list[dict[str, float]] = []
        result = cold_result
        for _ in range(WARM_SAMPLES):
            t0 = time.perf_counter()
            result = leg()
            samples.append((time.perf_counter() - t0) * 1000.0)
            component_samples.append(clock.take())
        spawn_mp = pytest.MonkeyPatch()
        try:
            with _count_spawns_attributed(spawn_mp) as warm_spawns:
                leg()
        finally:
            spawn_mp.undo()
        clock.take()
    clear_memos(hrr)
    recomputed = leg()
    return {
        "repo": str(root),
        "run_id": rd.name,
        "sizing": sizing_rel,
        "cold_ms": round(cold_ms, 1),
        "warm_ms": round(statistics.median(samples), 1),
        "git_spawns": sum(1 for s in warm_spawns if _is_git(s.argv)),
        "spawns": len(warm_spawns),
        "cold_git_spawns": sum(1 for s in cold_spawns if _is_git(s.argv)),
        "components": {n: round(statistics.median(c[n] for c in component_samples), 1) for n in COMPONENTS},
        "cold_components": {n: round(v, 1) for n, v in cold_components.items()},
        "equal": _without_engine_sha(result) == _without_engine_sha(recomputed),
        "bar_ms": BAR_MS,
    }


def measure_fixture(commits: int = 8) -> dict:
    """`measure` on a tmp halted run built by `submit_hook_resume_emit.build_fixture`; the tmp tree is removed."""
    from coordinator_core.benchmarks import submit_hook_resume_emit as fixture
    from coordinator_core.benchmarks.isolated_clone import rmtree_or_raise
    from coordinator_core.ops.dispatch_emit.ask_contract import record_dir
    from coordinator_core.benchmarks.isolated_clone import mkdtemp_for_clone

    scratch = mkdtemp_for_clone(Path(__file__).resolve().parents[2], prefix="fingerprint-leg-")
    try:
        root = scratch / "repo"
        root.mkdir()
        with fixture_settings_home(scratch):
            fixture.build_fixture(root, commits)
            return measure(root, record_dir(root, fixture.RUN_ID), fixture.SIZING_REL)
    finally:
        rmtree_or_raise(scratch, label="fingerprint-leg")


def main() -> int:
    declare_benchmark_origin()
    ap = argparse.ArgumentParser(description=__doc__)
    src = ap.add_mutually_exclusive_group()
    src.add_argument("--repo", default=".", help="the tree whose newest halted run is measured (default: .)")
    src.add_argument("--fixture", action="store_true", help="measure a tmp halted run instead of a real tree")
    ap.add_argument("--json", action="store_true", help="print one JSON object")
    ap.add_argument("--enforce-bar", action="store_true", help=f"exit 2 when warm_ms >= {BAR_MS:.0f}")
    args = ap.parse_args()
    try:
        result = measure_fixture() if args.fixture else measure(Path(args.repo))
    except NoHaltedRun as exc:
        print(str(exc), file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(result, sort_keys=True))
    else:
        for key, value in result.items():
            print(f"{key}: {value}")
        print(f"bar: {'OVER' if result['warm_ms'] >= BAR_MS else 'UNDER'} {BAR_MS:.0f}ms warm")
    return 2 if args.enforce_bar and result["warm_ms"] >= BAR_MS else 0


if __name__ == "__main__":
    sys.exit(main())
