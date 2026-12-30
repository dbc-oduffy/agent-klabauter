"""Falsifier for the emit stage's halted-withheld read in a fresh clone: `write_baseline.exclude_halted_withheld` over N `state/warp` run dirs and no `.coordinator-local/halt-withheld/`.

Fixture: N run dirs `state/warp/<id>/halted.json` (status halted). Every `withheld_every`-th run carries withheld
paths in `run_artifacts.withheld` plus a `withheld-prints.json`; the other halted runs carry a `manifest.json` footprint
and no withheld keys; every `not_halted_every`-th of those is `superseded` instead of halted. The timed span is one
`exclude_halted_withheld(root, captured, sizing, "self")` call with the process-wide index caches cleared.

One JSON line: `process_ms` (`time.process_time`, never wall clock), `spawns` (`subprocess.Popen` constructions plus
`os.spawn*`/`os.posix_spawn`/`os.system` calls), `index_files_created` (files that appear under `.coordinator-local/`
during the span), `sentinel_written` (the `.built-v3` sentinel exists afterwards), `runs_with_withheld`.

`--migrate`: when `halted_withheld_index` exposes `migrate_compact`, call it once before timing (outside the span); a
no-op where it is absent. `--count-repo <root>`: print `{"run_dirs", "halted_runs", "runs_with_withheld"}` for a real
checkout from each `halted.json`'s withheld keys, off the emit path.

Run: `python coordinator_core/benchmarks/fresh_clone_halted_index_emit_budget.py --run-dirs 7000 --withheld-every 10`.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import shutil
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Generator, Optional
from unittest import mock

DEFAULT_RUN_DIRS = 320
DEFAULT_WITHHELD_EVERY = 10
DEFAULT_NOT_HALTED_EVERY = 7
CAPTURED_SAMPLE = 64
SIZING = "state/sizings/subject.yaml"
LOCAL_DIR = ".coordinator-local"
RECORD_DIR_ROOT = "state/warp"
HALTED_FILE = "halted.json"
PRINTS_FILE = "withheld-prints.json"
SENTINEL_REL = f"{LOCAL_DIR}/halt-withheld/.built-v3"


def _run_id(i: int, stamp: str) -> str:
    return f"ask-{stamp}-{i:06x}"


def _withheld_path(i: int) -> str:
    return f"halted/withheld_{i}.txt"


def build_fixture(root: Path, run_dirs: int, withheld_every: int, not_halted_every: int = DEFAULT_NOT_HALTED_EVERY) -> list:
    """Synthesize `run_dirs` run dirs under `root`; the ids of the runs that carry withheld paths, in order.
    Run ids carry today's UTC stamp so none is stale against the index's age horizon."""
    from coordinator_core.ops.dispatch_emit.ask_fanout_contract import STATUS_HALTED

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
    withheld_ids = []
    for i in range(run_dirs):
        run_id = _run_id(i, stamp)
        record = root / RECORD_DIR_ROOT / run_id
        record.mkdir(parents=True, exist_ok=True)
        withholds = withheld_every > 0 and i % withheld_every == 0
        halted = withholds or not (not_halted_every > 0 and i % not_halted_every == 0)
        marker: dict = {"status": STATUS_HALTED if halted else "superseded", "sizing_rel": f"state/sizings/halted-{i}.yaml"}
        if withholds:
            marker["run_artifacts"] = {"withheld": {_withheld_path(i): "withheld at halt"}}
            (record / PRINTS_FILE).write_text(json.dumps({_withheld_path(i): f"blob{i}"}), encoding="utf-8")
            withheld_ids.append(run_id)
        (record / HALTED_FILE).write_text(json.dumps(marker), encoding="utf-8")
        (record / "manifest.json").write_text(
            json.dumps({"rows": [{"id": "C1", "writes": [f"src/bench/file_{i}.txt", f"src/bench/test_{i}.py"]}]}),
            encoding="utf-8",
        )
    return withheld_ids


def captured_for(run_dirs: int, withheld_every: int) -> dict:
    """The live-tree fingerprints the stage captures: a sample of withheld paths (print-equal) and of this run's own."""
    withheld = [i for i in range(run_dirs) if withheld_every > 0 and i % withheld_every == 0][:CAPTURED_SAMPLE]
    captured = {_withheld_path(i): f"blob{i}" for i in withheld}
    captured.update({f"src/own/file_{j}.txt": f"own{j}" for j in range(CAPTURED_SAMPLE)})
    return captured


def _reset_caches() -> None:
    """Drop the index module's process-wide memos (parse stat cache, snapshot, any compact-file memo)."""
    from coordinator_core.ops.dispatch_emit import halted_withheld_index as idx

    for name in dir(idx):
        value = getattr(idx, name)
        if name in ("_STAT_CACHE", "_SNAPSHOT") or (name.startswith("_") and "COMPACT" in name.upper() and not callable(value)):
            clear = getattr(value, "clear", None)
            if callable(clear):
                clear()
    forget = getattr(idx, "forget_fresh", None)
    if callable(forget):
        forget()


@contextlib.contextmanager
def counting_spawns() -> Generator[list]:
    """Yield a one-cell counter of process spawns: `Popen.__init__` plus the `os` spawn family where present."""
    counter = [0]
    real_init = subprocess.Popen.__init__

    def popen_init(self, *args, **kwargs) -> None:  # noqa: ANN001
        counter[0] += 1
        return real_init(self, *args, **kwargs)

    def counted(real: Callable) -> Callable:
        def wrapper(*args, **kwargs) -> object:  # noqa: ANN001
            counter[0] += 1
            return real(*args, **kwargs)

        return wrapper

    with contextlib.ExitStack() as stack:
        stack.enter_context(mock.patch.object(subprocess.Popen, "__init__", popen_init))
        for name in ("spawnl", "spawnle", "spawnlp", "spawnlpe", "spawnv", "spawnve", "spawnvp", "spawnvpe", "posix_spawn", "posix_spawnp", "system"):
            real = getattr(os, name, None)
            if real is not None:
                stack.enter_context(mock.patch.object(os, name, counted(real)))
        yield counter


def _files_under(path: Path) -> set:
    found = set()
    for base, _dirs, files in os.walk(path):
        for name in files:
            found.add(os.path.join(base, name))
    return found


def run_benchmark(
    base: Optional[Path] = None, run_dirs: int = DEFAULT_RUN_DIRS, withheld_every: int = DEFAULT_WITHHELD_EVERY,
    migrate: bool = False,
) -> dict:
    """The one-line report for a fresh clone of `run_dirs` run dirs built under `base` (a throwaway folder, removed
    afterwards, when None)."""
    from coordinator_core.ops.dispatch_emit import halted_withheld_index as idx
    from coordinator_core.ops.dispatch_emit.write_baseline import exclude_halted_withheld
    from coordinator_core.benchmarks.isolated_clone import mkdtemp_for_clone

    owned = base is None
    root = (
        mkdtemp_for_clone(Path(__file__).resolve().parents[2], prefix="fresh-clone-halted-index-")
        if owned
        else Path(base)
    )
    try:
        withheld_ids = build_fixture(root, run_dirs, withheld_every)
        captured = captured_for(run_dirs, withheld_every)
        migrator = getattr(idx, "migrate_compact", None)
        migrated = bool(migrate and callable(migrator))
        if migrated:
            subprocess.run(
                ["git", "init", "-q", str(root)], check=True, capture_output=True,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            migrator(root)
        _reset_caches()
        before = _files_under(root / LOCAL_DIR)
        with counting_spawns() as spawns:
            start = time.process_time()
            kept = exclude_halted_withheld(root, captured, SIZING, "self")
            process_ms = round((time.process_time() - start) * 1000.0, 1)
        created = _files_under(root / LOCAL_DIR) - before
        return {
            "run_dirs": run_dirs,
            "withheld_every": withheld_every,
            "migrated": migrated,
            "process_ms": process_ms,
            "spawns": spawns[0],
            "index_files_created": len(created),
            "sentinel_written": (root / SENTINEL_REL).exists(),
            "runs_with_withheld": len(withheld_ids),
            "excluded_paths": len(captured) - len(kept),
        }
    finally:
        _reset_caches()
        if owned:
            shutil.rmtree(root, ignore_errors=True)


def count_repo(root: Path) -> dict:
    """`{"run_dirs", "halted_runs", "runs_with_withheld"}` for a checkout, from each `halted.json`'s withheld keys."""
    warp = Path(root) / RECORD_DIR_ROOT
    run_dirs = halted = withheld = 0
    for name in sorted(os.listdir(warp)) if warp.is_dir() else []:
        if not (warp / name).is_dir():
            continue
        run_dirs += 1
        try:
            marker = json.loads((warp / name / HALTED_FILE).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(marker, dict):
            continue
        halted += marker.get("status") == "halted"
        arts = marker.get("run_artifacts")
        keys = arts.get("withheld") if isinstance(arts, dict) else None
        withheld += bool(isinstance(keys, dict) and any(isinstance(k, str) and k for k in keys))
    return {"run_dirs": run_dirs, "halted_runs": halted, "runs_with_withheld": withheld}


def main(argv: Optional[list] = None) -> int:
    from coordinator_core.benchmarks import declare_benchmark_origin

    declare_benchmark_origin()
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--run-dirs", type=int, default=DEFAULT_RUN_DIRS)
    parser.add_argument("--withheld-every", type=int, default=DEFAULT_WITHHELD_EVERY)
    parser.add_argument("--migrate", action="store_true")
    parser.add_argument("--count-repo", metavar="ROOT")
    args = parser.parse_args(argv)
    report = (
        count_repo(Path(args.count_repo)) if args.count_repo
        else run_benchmark(run_dirs=args.run_dirs, withheld_every=args.withheld_every, migrate=args.migrate)
    )
    print(json.dumps(report, separators=(",", ":")))
    return 0


if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    sys.exit(main())
