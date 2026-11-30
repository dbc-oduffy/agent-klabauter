"""Per-axis process time and spawn count of the amplification gates' corpus setup.

Each (gate, impl, axis) is measured in its own fresh interpreter, inside a memory-capped job:
`budgeted/uncached` is `_build_corpus_uncached`, `budgeted/incremental` is `corpus_incremental`,
`per-item/incremental` is `scan_incremental`. Axes: cold (empty cache), warm-unchanged (cache from
the cold run), warm-one-edit (a copied scoped tree, one file rewritten). Process time is
`time.process_time` for the first call and `in_process_time_ms` for the steady state; spawns come
from `benchmarks.spawn_counter`. An implementation that does not exist yet reports `not_implemented`.
`--pytest-process` measures whole fresh `python -m pytest <gate module>` processes (tree process
time and procs from `single_invocation_tree_process_time`, plus `ast.parse` calls in the session);
each run is minutes long, so it is the EM's leg.

    python coordinator_core/benchmarks/amp_corpus_setup.py [--gate budgeted|per-item|all] [--json]
    python coordinator_core/benchmarks/amp_corpus_setup.py --pytest-process [FILE ...] [--repeat 2]
"""

from __future__ import annotations

import argparse
import ast
import importlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from pathlib import Path

_REPO = Path(__file__).resolve().parents[2]
if str(_REPO) not in sys.path:
    sys.path.insert(0, str(_REPO))

AXES = ("cold", "warm-unchanged", "warm-one-edit")
PLAN = (
    ("budgeted", "uncached", ("cold",)),
    ("budgeted", "incremental", AXES),
    ("per-item", "incremental", AXES),
)
GATE_MODULES = {
    "budgeted": "coordinator_core.tests.test_no_uncounted_spawn_on_budgeted_path",
    "per-item": "coordinator_core.tests.test_no_unbatched_per_item_git_spawn",
}
PLUGIN = "coordinator_core.benchmarks.amp_corpus_setup"
BAR_MS = 500.0
EDIT_TARGET = "coordinator_core/atomic_replace.py"
MEMORY_CAP_BYTES = 8 << 30
WORKER_TIMEOUT_S = 900
PARSE_COUNT_ENV = "AMP_CORPUS_SETUP_PARSE_COUNT_FILE"


class _ParseCounter:
    """Counts `ast.parse` calls between `install` and `remove`."""

    def __init__(self) -> None:
        self.count = 0
        self._real = ast.parse

    def install(self) -> None:
        def counting(*args, **kwargs) -> ast.AST:
            self.count += 1
            return self._real(*args, **kwargs)

        setattr(ast, "parse", counting)

    def remove(self) -> None:
        setattr(ast, "parse", self._real)


_session_parses = _ParseCounter()


def pytest_sessionstart(session) -> None:
    """Plugin hook: counts the session's `ast.parse` calls when `PARSE_COUNT_ENV` is set."""
    if os.environ.get(PARSE_COUNT_ENV):
        _session_parses.install()


def pytest_sessionfinish(session, exitstatus) -> None:
    """Plugin hook: writes the session's `ast.parse` call count to the `PARSE_COUNT_ENV` file."""
    path = os.environ.get(PARSE_COUNT_ENV)
    if path:
        Path(path).write_text(str(_session_parses.count), encoding="utf-8")


def _timed(fn) -> tuple:
    """`(result, process_time_ms, spawns, ast_parse_calls)` of one call."""
    import pytest

    from coordinator_core.benchmarks.spawn_counter import _count_spawns_attributed

    parses = _ParseCounter()
    parses.install()
    start = time.process_time()
    try:
        with _count_spawns_attributed(pytest.MonkeyPatch()) as spawned:
            result = fn()
    finally:
        elapsed = time.process_time() - start
        parses.remove()
    return result, elapsed * 1000.0, len(spawned), parses.count


def _copy_scoped_sources(gate_mod, dest: Path) -> tuple[Path, ...]:
    ignore = shutil.ignore_patterns("tests", "test_*", "__pycache__", "*.pyc")
    for root in gate_mod._GATE_SCOPE_ROOTS:
        shutil.copytree(gate_mod._REPO_ROOT / root, dest / root, ignore=ignore)
    return (dest,)


def _incremental_fn(gate: str) -> Callable:
    if gate == "budgeted":
        from coordinator_core.tests._amp_corpus_incremental import corpus_incremental

        return corpus_incremental
    from coordinator_core.tests._amp_scan_incremental import scan_incremental

    return scan_incremental


def _measure_uncached(gate: str, mod, rec: dict) -> None:
    roots = tuple(mod._REPO_ROOT / r for r in mod._GATE_SCOPE_ROOTS)
    if gate == "budgeted":
        thunk = mod._build_corpus_uncached
    else:
        thunk = lambda: mod.find_unbatched_per_item_spawns(roots)  # noqa: E731
    _, ms, spawns, parses = _timed(thunk)
    rec.update(first_call_ms=round(ms, 1), spawns=spawns, ast_parse_calls=parses)


def _measure_incremental(gate: str, axis: str, mod, state: Path, rec: dict) -> None:
    from coordinator_core.benchmarks.process_time import in_process_time_ms

    inc = _incremental_fn(gate)
    roots = tuple(mod._REPO_ROOT / r for r in mod._GATE_SCOPE_ROOTS)
    cache = state / "cache"
    step = lambda: inc(roots, cache)  # noqa: E731
    if axis == "warm-one-edit":
        roots = _copy_scoped_sources(mod, state / "tree")
        cache = state / "cache-edit"
        target = state / "tree" / EDIT_TARGET
        original = target.read_bytes()
        variants = (original + b"\n# edit-a\n", original + b"\n# edit-bb\n")
        inc(roots, cache)
        flip = {"n": 0}

        def step() -> tuple:
            flip["n"] ^= 1
            target.write_bytes(variants[flip["n"]])
            return inc(roots, cache)

    (_, stats), ms, spawns, parses = _timed(step)
    rec.update(
        first_call_ms=round(ms, 1),
        spawns=spawns,
        ast_parse_calls=parses,
        tree_hit=stats.tree_hit,
        summarised=len(stats.summarised),
        reanalysed=len(stats.reanalysed),
        files_parsed=len(stats.parsed),
    )
    if axis != "cold":
        steady, _, steady_spawns, _ = _timed(lambda: in_process_time_ms(step))
        rec.update(steady_ms=steady["process_time_ms"], spawns=spawns + steady_spawns)


def _worker(gate: str, impl: str, axis: str, state: Path) -> int:
    rec = {"gate": gate, "impl": impl, "axis": axis, "status": "ok"}
    begin = time.process_time()
    mod = importlib.import_module(GATE_MODULES[gate])
    rec["import_ms"] = round((time.process_time() - begin) * 1000.0, 1)
    try:
        if impl == "uncached":
            _measure_uncached(gate, mod, rec)
        else:
            _measure_incremental(gate, axis, mod, state, rec)
    except NotImplementedError as exc:
        rec.update(status="not_implemented", detail=str(exc))
    except Exception as exc:
        rec.update(status="error", detail=f"{type(exc).__name__}: {exc}")
    rec["process_cpu_ms_total"] = round(time.process_time() * 1000.0, 1)
    print(json.dumps(rec))
    return 0


def _run_worker(gate: str, impl: str, axis: str, state: Path) -> dict:
    from coordinator_core.diagnostics.contained_run import spawn_in_capped_job

    argv = [sys.executable, str(Path(__file__).resolve()), "--worker", gate, impl, axis, str(state)]
    proc, close = spawn_in_capped_job(
        argv,
        popen_kwargs={
            "stdout": subprocess.PIPE,
            "stderr": subprocess.PIPE,
            "text": True,
            "cwd": str(_REPO),
        },
        job_memory_limit_bytes=MEMORY_CAP_BYTES,
    )
    try:
        out, err = proc.communicate(timeout=WORKER_TIMEOUT_S)
        tree_cpu_s = close.tree_cpu_s()
    except subprocess.TimeoutExpired:
        return {"gate": gate, "impl": impl, "axis": axis, "status": "error", "detail": "timeout"}
    finally:
        close()
    lines = [ln for ln in out.splitlines() if ln.startswith("{")]
    if proc.returncode != 0 or not lines:
        detail = f"rc={proc.returncode} {err.strip()[-300:]}"
        return {"gate": gate, "impl": impl, "axis": axis, "status": "error", "detail": detail}
    rec = json.loads(lines[-1])
    if tree_cpu_s is not None:
        rec["tree_cpu_ms"] = round(tree_cpu_s * 1000.0, 1)
    return rec


def _verdict(rec: dict) -> str:
    if rec["impl"] != "incremental" or rec["status"] != "ok" or rec["axis"] == "cold":
        return "n/a"
    within = rec.get("steady_ms", BAR_MS) < BAR_MS and rec["spawns"] == 0
    return "PASS" if within else "FAIL"


def _run_matrix(gates: tuple[str, ...], work: Path) -> list[dict]:
    records = []
    for gate, impl, axes in PLAN:
        if gate not in gates:
            continue
        state = work / f"{gate}-{impl}"
        state.mkdir()
        for axis in axes:
            rec = _run_worker(gate, impl, axis, state)
            rec["verdict"] = _verdict(rec)
            records.append(rec)
            if axis == "cold" and rec["status"] != "ok":
                break
    return records


def _run_pytest_process(targets: list[str], repeat: int, work: Path) -> list[dict]:
    from coordinator_core.benchmarks.process_time import single_invocation_tree_process_time

    records = []
    for target in targets:
        for run in range(repeat):
            count_file = work / f"parses-{len(records)}.txt"
            env = {**os.environ, PARSE_COUNT_ENV: str(count_file)}
            out_path = work / f"pytest-{len(records)}.out"
            result = single_invocation_tree_process_time(
                [sys.executable, "-m", "pytest", "-p", PLUGIN, "-q", target],
                env=env,
                cwd=str(_REPO),
                stdout_path=str(out_path),
                stderr_path=str(out_path) + ".err",
            )
            parses = count_file.read_text(encoding="utf-8") if count_file.exists() else None
            records.append(
                {
                    "target": target,
                    "run": run + 1,
                    "process_time_ms": round(result["process_time_ms"], 1),
                    "spawns": result["procs"] - 1,
                    "rc": result["rc"],
                    "ast_parse_calls": None if parses is None else int(parses),
                }
            )
    return records


def _print_table(records: list[dict]) -> None:
    cols = ("gate", "impl", "axis", "status", "first_call_ms", "steady_ms", "spawns")
    cols += ("ast_parse_calls", "files_parsed", "reanalysed", "verdict")
    print(" | ".join(cols))
    for rec in records:
        print(" | ".join(str(rec.get(c, "-")) for c in cols))
    print("uncached rows carry no persisted state: warm-unchanged and warm-one-edit cost the same as cold.")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument("--gate", choices=("budgeted", "per-item", "all"), default="all")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--pytest-process", nargs="*", metavar="FILE", default=None)
    ap.add_argument("--repeat", type=int, default=2)
    ap.add_argument("--worker", nargs=4, metavar=("GATE", "IMPL", "AXIS", "STATE"), help=argparse.SUPPRESS)
    args = ap.parse_args(argv)
    if args.worker:
        gate, impl, axis, state = args.worker
        return _worker(gate, impl, axis, Path(state))

    work = Path(tempfile.mkdtemp(prefix="amp-corpus-setup-"))
    try:
        if args.pytest_process is not None:
            targets = args.pytest_process or [
                "coordinator_core/tests/test_no_uncounted_spawn_on_budgeted_path.py",
                "coordinator_core/tests/test_no_unbatched_per_item_git_spawn.py",
            ]
            records = _run_pytest_process(targets, args.repeat, work)
        else:
            gates = tuple(GATE_MODULES) if args.gate == "all" else (args.gate,)
            records = _run_matrix(gates, work)
    finally:
        shutil.rmtree(work, ignore_errors=True)
    if args.json:
        print(json.dumps(records, indent=2))
    elif args.pytest_process is None:
        _print_table(records)
    else:
        for rec in records:
            print(rec)
    failed = any(r.get("status") == "error" or r.get("verdict") == "FAIL" or r.get("rc") not in (None, 0) for r in records)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
