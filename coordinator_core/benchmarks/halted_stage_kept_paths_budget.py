"""Process-time budget for staging a run beside a halted run that holds kept paths, over a clone of this repo.

Times the default `dispatch.ask_stage` `_handler` (parent plus child-process CPU) over a `--shared` clone that
shares this repo's object store and carries one halted run record keeping blobs for tracked paths; prints
process_ms, git_spawns, samples and the stage-path pure-Python object reads.
Run: `python coordinator_core/benchmarks/halted_stage_kept_paths_budget.py [--samples N] [--kept-paths K]
[--assert-under-ms N]`; with `--assert-under-ms` it exits 1 when the median process time is at or above N.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import statistics
import sys
import time
from pathlib import Path
from typing import Iterator

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

import pytest

from coordinator_core.benchmarks import declare_benchmark_origin, fixture_settings_home
from coordinator_core.benchmarks.isolated_clone import (
    _silence_clone_git_daemons,
    mkdtemp_for_clone,
    reap_processes_under,
    rmtree_or_raise,
)
from coordinator_core.benchmarks.process_time import in_process_time_ms
from coordinator_core.benchmarks.spawn_counter import _count_spawns_attributed
from coordinator_core.git.run import run_git

DEFAULT_SAMPLES = 5
DEFAULT_KEPT_PATHS = 3
MIN_SAMPLES = 5
HALTED_RUN_ID_TAIL = "b0c0de"
PRIOR_RUN_ID_TAIL = "0ddead"
THREAD_CAP_VARS = (
    "OMP_NUM_THREADS", "MKL_NUM_THREADS", "OPENBLAS_NUM_THREADS", "NUMEXPR_NUM_THREADS", "VECLIB_MAXIMUM_THREADS",
)

REPO_ROOT = Path(__file__).resolve().parents[2]


def _git(cwd: Path, *args: str, input: bytes | None = None) -> str:
    result = run_git(
        ["-c", "core.fsmonitor=false", "-c", "core.longpaths=true", *args], cwd=str(cwd), input=input,
    )
    if result.returncode != 0:
        raise RuntimeError(f"halted-stage-kept-paths: git {args[0]} rc={result.returncode}: {result.stderr.strip()}")
    return result.stdout


@contextlib.contextmanager
def shared_clone(source_root: Path) -> Iterator[Path]:
    """Yield a throwaway `--shared` clone of `source_root`'s HEAD whose index holds every tracked path and whose
    worktree holds none; it borrows the source's object store, so its pack and loose shape is the real one.
    `isolated_clone.fresh_git_clone` checks the full tree out under a 30s ceiling this repo's size outruns."""
    tmp = mkdtemp_for_clone(source_root, prefix="hstage-")
    try:
        dest = tmp / "c"
        _git(tmp, "clone", "-q", "--shared", "--no-checkout", str(source_root), str(dest))
        _silence_clone_git_daemons(dest)
        _git(dest, "read-tree", "HEAD")
        yield dest
    finally:
        reaped = reap_processes_under(tmp)
        rmtree_or_raise(tmp, label="halted-stage-kept-paths", reaped=reaped)


def children_cpu_ms() -> float | None:
    """Cumulative user+system CPU of this process's waited-for children, ms; None where the OS exposes none."""
    try:
        import resource
    except ImportError:
        return None
    usage = resource.getrusage(resource.RUSAGE_CHILDREN)
    return (usage.ru_utime + usage.ru_stime) * 1000.0


def tracked_paths(clone: Path, count: int) -> list:
    """`count` tracked python files of `clone`'s HEAD, sorted, from under `coordinator_core/ops`."""
    out = _git(clone, "ls-files", "-z", "--", "coordinator_core/ops/dispatch_emit/*.py")
    paths = sorted(p for p in out.split("\0") if p and "/tests/" not in p)
    if len(paths) < count:
        raise RuntimeError(f"halted_stage_kept_paths_budget: {clone} tracks {len(paths)} paths, need {count}")
    return paths[:count]


def seed_halted_run(clone: Path, paths: list) -> str:
    """Write one halted run record in `clone` withholding `paths`, each kept as a blob differing from HEAD, and
    mint its run token inside the TTL; return its run id."""
    from coordinator_core.ops.dispatch_emit import run_token

    run_id = f"ask-{time.strftime('%Y%m%dT%H%M%S', time.gmtime(time.time() - 120))}-{HALTED_RUN_ID_TAIL}"
    sizing = "state/sizings/halted-kept-fixture.yaml"
    record = clone / "state" / "warp" / run_id
    record.mkdir(parents=True, exist_ok=True)
    (clone / sizing).parent.mkdir(parents=True, exist_ok=True)
    (clone / sizing).write_text("status: open\n", encoding="utf-8", newline="\n")
    kept = {}
    for rel in paths:
        content = (clone / rel).read_bytes() + b"\n# kept by the halted fixture\n"
        kept[rel] = _git(clone, "hash-object", "-w", "--stdin", input=content).strip()
    (record / "run.json").write_text(json.dumps({"sizing_rel": sizing}), encoding="utf-8", newline="\n")
    (record / "halted.json").write_text(
        json.dumps({
            "status": "halted", "sizing_rel": sizing,
            "run_artifacts": {"withheld": {rel: "halt-record-only" for rel in paths}},
        }),
        encoding="utf-8", newline="\n",
    )
    (record / "kept.json").write_text(
        json.dumps({"chunks": {"X1": {"paths": kept}}, "plan_gate": None}), encoding="utf-8", newline="\n"
    )
    run_token.mint(clone, run_id, "scratch/warp/halted-fixture.mjs", session_id=None)
    return run_id


def seed_own_delta(clone: Path, run_id: str, paths: list) -> dict:
    """Give `run_id` an evicted own-delta record over `paths` (what a refire restores into the tree on stage),
    each own blob differing from HEAD and written to the object store; return `{path: HEAD bytes}`, the tree
    state the restore requires before it writes."""
    record = clone / "state" / "warp" / run_id
    record.mkdir(parents=True, exist_ok=True)
    heads: dict = {}
    evicted: dict = {}
    delta: dict = {}
    for rel in paths:
        head_bytes = (clone / rel).read_bytes()
        heads[rel] = head_bytes
        head_sha = _git(clone, "hash-object", "--", rel).strip()
        own = _git(clone, "hash-object", "-w", "--stdin", input=head_bytes + b"\n# own delta\n").strip()
        evicted[rel] = {"blob": own, "head": head_sha}
        delta[rel] = {"blob": own, "base": head_sha}
    (record / "manifest.json").write_text(
        json.dumps({"rows": [], "doc_writes": [], "review_declared_paths": list(paths)}), encoding="utf-8", newline="\n"
    )
    (record / "evicted.json").write_text(json.dumps(evicted), encoding="utf-8", newline="\n")
    (record / "withheld-own-delta.json").write_text(json.dumps({"paths": delta}), encoding="utf-8", newline="\n")
    return heads


def _count_object_reads(mp: pytest.MonkeyPatch) -> list:
    """Wrap the pure-Python object read; the returned list gains one entry per call."""
    from coordinator_core.git import git_objects

    calls: list = []
    real = git_objects._read_object

    def counting(*a, **kw) -> object:
        calls.append(1)
        return real(*a, **kw)

    mp.setattr(git_objects, "_read_object", counting)
    return calls


def measure(
    samples: int = DEFAULT_SAMPLES, kept_paths: int = DEFAULT_KEPT_PATHS, source_root: Path = REPO_ROOT,
) -> dict:
    """Median process_ms of the default `ask_stage._handler` over a clone with a halted kept-path run, plus
    git_spawns and pure-Python object reads of one extra call. Raises ValueError below MIN_SAMPLES."""
    if samples < MIN_SAMPLES:
        raise ValueError(f"halted_stage_kept_paths_budget: samples must be >= {MIN_SAMPLES}, got {samples}")
    from coordinator_core import warp_live
    from coordinator_core.ops.dispatch_emit import ask_stage, ask_stage_receipt
    from coordinator_core.ops.dispatch_emit.tests._size_l_plan import build_size_l_plan
    from coordinator_core.temp_layout import make_managed_temp_dir

    managed = make_managed_temp_dir(prefix="halted-stage-managed-")
    mp = pytest.MonkeyPatch()
    try:
        with shared_clone(Path(source_root)) as clone:
            mp.setattr(warp_live, "managed_tempdir", lambda: managed)
            mp.setattr(warp_live, "legacy_top_level_path", lambda name: managed / name)
            paths = tracked_paths(clone, kept_paths)
            _git(clone, "checkout-index", "-f", "--", *paths)
            halted_id = seed_halted_run(clone, paths)
            repo_root, plan_rel, run_id = build_size_l_plan(clone, rows=len(paths), live_tokens=0)
            prior_id = f"ask-{time.strftime('%Y%m%dT%H%M%S', time.gmtime(time.time() - 600))}-{PRIOR_RUN_ID_TAIL}"
            heads = seed_own_delta(clone, prior_id, paths)
            (clone / "state" / "warp" / run_id).mkdir(parents=True, exist_ok=True)
            (clone / "state" / "warp" / run_id / "run.json").write_text(
                json.dumps({"resumed_from": prior_id}), encoding="utf-8", newline="\n"
            )
            script = repo_root / "scratch" / "warp" / f"{run_id}.workflow.mjs"
            script.parent.mkdir(parents=True, exist_ok=True)
            script.write_text("// run script fixture\nconst _STAGED_INLINE = null;\n", encoding="utf-8", newline="\n")
            plan = repo_root / plan_rel
            text = plan.read_text(encoding="utf-8")
            for i, rel in enumerate(paths, start=1):
                text = text.replace(f"pkg/mod_{i}.py", rel)
            plan.write_text(text, encoding="utf-8", newline="\n")

            def handler_call() -> dict:
                record = ask_stage.record_dir(repo_root, run_id)
                for name in (ask_stage_receipt.RECEIPT_NAME, "manifest.json"):
                    (record / name).unlink(missing_ok=True)
                for rel, head_bytes in heads.items():  # the restore only writes over a tree still at HEAD
                    (repo_root / rel).write_bytes(head_bytes)
                reply = ask_stage._handler({"run_id": run_id, "plan_path": plan_rel, "writes": list(paths)}, repo_root)
                assert "manifest_handle" in reply, f"handler refused: {reply}"
                return reply

            ask_stage.stage(repo_root, run_id=run_id, plan_rel=plan_rel, session_id=None)  # writes the run script the handler reads
            handler_call()  # lazy imports and first-touch caches are not the op
            with _count_spawns_attributed(mp) as spawns:
                reads = _count_object_reads(mp)
                handler_call()
                spawn_count = len(spawns)
                read_count = len(reads)

            totals = {"calls": 0}
            before_children = children_cpu_ms()

            def counted() -> dict:
                totals["calls"] += 1
                return handler_call()

            parent_ms: list = []
            children_ms: list = []
            for _ in range(samples):
                c0 = children_cpu_ms()
                calls0 = totals["calls"]
                parent = in_process_time_ms(counted, warmup=0)["process_time_ms"]
                c1 = children_cpu_ms()
                calls = totals["calls"] - calls0
                child = ((c1 - c0) / calls) if c0 is not None and calls else 0.0
                parent_ms.append(parent)
                children_ms.append(child)
            process = [p + c for p, c in zip(parent_ms, children_ms)]
            return {
                "process_ms": round(statistics.median(process), 1),
                "parent_ms": round(statistics.median(parent_ms), 1),
                "children_ms": round(statistics.median(children_ms), 1),
                "children_measured": before_children is not None,
                "git_spawns": spawn_count,
                "pure_python_object_reads": read_count,
                "samples": samples,
                "sample_process_ms": [round(v, 1) for v in process],
                "kept_paths": len(paths),
                "halted_run": halted_id,
            }
    finally:
        mp.undo()
        import shutil

        shutil.rmtree(managed, ignore_errors=True)


def main(argv: list | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--samples", type=int, default=DEFAULT_SAMPLES)
    ap.add_argument("--kept-paths", type=int, default=DEFAULT_KEPT_PATHS)
    ap.add_argument("--assert-under-ms", type=float, default=None)
    args = ap.parse_args(argv)
    declare_benchmark_origin()
    from coordinator_core.temp_layout import managed_temp_dir

    with managed_temp_dir(prefix="halted-stage-home-") as home, fixture_settings_home(home):
        result = measure(args.samples, args.kept_paths)
    for key, value in result.items():
        print(f"{key}: {value}")
    if args.assert_under_ms is not None and result["process_ms"] >= args.assert_under_ms:
        print(f"FAIL: median process_ms {result['process_ms']} >= {args.assert_under_ms}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
