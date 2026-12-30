"""Cost of the per-commit publisher copy against loading the same publisher imports from a pinned commit.

`--mode copy` runs `commit_clone.py` as it stood at `--loader-sha` (read with `git show`, so the
mode outlives the file) into a fresh throwaway cache, then imports PROBE_MODULES from the clone:
`cold` is the first run against the cache, `warm` the second. `--mode pinned` activates
`pinned_source` and imports the same modules from the checkout. Every sample is a fresh
interpreter; process time covers that interpreter and its children. Samples are interleaved and
medians reported. A sample whose imports did not come from the measured tree raises.
"""

from __future__ import annotations

import argparse
import json
import shutil
import statistics
import sys
from pathlib import Path

from coordinator_core.benchmarks import process_time
from coordinator_core.benchmarks.isolated_clone import mkdtemp_for_clone, rmtree_or_raise
from coordinator_core.git.run import run_git

BASELINE_SHA = "7538533183a0b542e8844b86bd875962706acea4"
CLONE_MODULE_REL = "coordinator/bin/lib/commit_clone.py"
PINNED_MODULE_REL = "coordinator/bin/lib/pinned_source.py"
PROBE_MODULES = (
    "coordinator_core.percolate.source_preflight",
    "coordinator_core.percolate.surface",
    "coordinator_core.percolate.round",
    "percolate.targets",
    "percolate.import_closure",
)

_CHILD_PRELUDE = """\
import importlib, importlib.util, json, os, sys
spec_path, repo, sha, tree_or_cache, modules = sys.argv[1], sys.argv[2], sys.argv[3], sys.argv[4], sys.argv[5:]
def load(name):
    spec = importlib.util.spec_from_file_location(name, spec_path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod
def prove(tree):
    root = os.path.normcase(os.path.realpath(tree)) + os.sep
    for name in modules:
        found = os.path.normcase(os.path.realpath(importlib.import_module(name).__file__))
        if not found.startswith(root):
            raise SystemExit(f"{name} came from {found}, not {tree}")
"""

_COPY_CHILD = _CHILD_PRELUDE + """\
from pathlib import Path
cc = load("_cost_commit_clone")
def count(d):
    return sum(1 for p in Path(d).rglob("*") if p.is_file() and "__pycache__" not in p.parts)
before = count(tree_or_cache) if os.path.isdir(tree_or_cache) else 0
clone = cc.materialise_commit_clone(Path(repo), sha, Path(tree_or_cache))
sys.path[:0] = [str(clone), str(clone / "coordinator" / "lib")]
sys.meta_path.append(cc._CommitFill(clone))
prove(str(clone))
print(json.dumps({"files": count(tree_or_cache) - before}))
"""

_PINNED_CHILD = _CHILD_PRELUDE + """\
ps = load("pinned_source")
ps.activate(tree_or_cache, sha)
sys.path[:0] = [tree_or_cache, os.path.join(tree_or_cache, "coordinator", "lib")]
prove(tree_or_cache)
print(json.dumps({"files": 0}))
"""


class SampleError(RuntimeError):
    """A sample did not succeed, so its timing is not a measurement."""


def _git(repo: Path, *args: str) -> bytes:
    result = run_git(["--no-optional-locks", "-C", str(repo), *args], binary=True)
    if not result.ok:
        raise SampleError(f"git {args[0]} failed ({result.cause}): {result.stderr.strip()}")
    return result.stdout_bytes


def _sample(code: str, scratch: Path, args: list[str]) -> dict:
    """One fresh interpreter running `code`: its wall ms, tree process ms and files written."""
    out, err = scratch / "sample.out", scratch / "sample.err"
    result = process_time.single_invocation_tree_process_time(
        [sys.executable, "-c", code, *args], cwd=str(scratch), stdout_path=str(out), stderr_path=str(err)
    )
    if result["rc"] != 0:
        raise SampleError(f"sample exited {result['rc']}: {err.read_text(encoding='utf-8', errors='replace')[-2000:]}")
    files = json.loads(out.read_text(encoding="utf-8").strip().splitlines()[-1])["files"]
    return {"wall_ms": result["wall_ms"], "process_ms": result["process_time_ms"], "files": files}


def _median(samples: list[dict]) -> dict:
    return {key: statistics.median(s[key] for s in samples) for key in ("wall_ms", "process_ms", "files")}


def measure_copy(
    repo: Path, sha: str, loader_sha: str, samples: int, scratch: Path, modules: tuple[str, ...]
) -> dict[str, dict]:
    """{'cold': medians, 'warm': medians}; each pair shares one fresh cache, removed afterwards."""
    loader = scratch / "commit_clone_at_loader_sha.py"
    loader.write_bytes(_git(repo, "show", f"{loader_sha}:{CLONE_MODULE_REL}"))
    runs: dict[str, list[dict]] = {"cold": [], "warm": []}
    for i in range(samples):
        cache = scratch / f"cache-{i}"
        args = [str(loader), str(repo), sha, str(cache), *modules]
        for leg in ("cold", "warm"):
            runs[leg].append(_sample(_COPY_CHILD, scratch, args))
        shutil.rmtree(cache, ignore_errors=True)
    return {leg: _median(rows) for leg, rows in runs.items()}


def measure_pinned(repo: Path, sha: str, samples: int, scratch: Path, modules: tuple[str, ...]) -> dict[str, dict]:
    """{'pinned': medians} over `samples` interpreters that activate the pin and import `modules`."""
    args = [str(repo / PINNED_MODULE_REL), str(repo), sha, str(repo), *modules]
    return {"pinned": _median([_sample(_PINNED_CHILD, scratch, args) for _ in range(samples)])}


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--mode", choices=("copy", "pinned"), required=True)
    parser.add_argument("--repo", type=Path, default=Path(__file__).resolve().parents[2])
    parser.add_argument("--sha", help=f"commit to load (default: copy {BASELINE_SHA[:10]}, pinned HEAD)")
    parser.add_argument("--loader-sha", default=BASELINE_SHA, help="commit commit_clone.py is read from")
    parser.add_argument("--samples", type=int, default=5)
    parser.add_argument("--module", action="append", help="module to import (repeatable; replaces the default set)")
    return parser


def main(argv: list[str] | None = None) -> int:
    opts = _parser().parse_args(argv)
    if opts.samples < 1:
        print("--samples must be at least 1", file=sys.stderr)
        return 2
    repo = opts.repo.resolve()
    modules = tuple(opts.module or PROBE_MODULES)
    if opts.mode == "pinned" and not (repo / PINNED_MODULE_REL).is_file():
        print(f"pinned: unavailable ({PINNED_MODULE_REL} is not in {repo})")
        return 1
    scratch = mkdtemp_for_clone(repo, prefix="publish-commit-copy-cost-")
    try:
        wanted = opts.sha or (BASELINE_SHA if opts.mode == "copy" else "HEAD")
        sha = _git(repo, "rev-parse", "--verify", f"{wanted}^{{commit}}").decode().strip()
        if opts.mode == "copy":
            legs = measure_copy(repo, sha, opts.loader_sha, opts.samples, scratch, modules)
        else:
            legs = measure_pinned(repo, sha, opts.samples, scratch, modules)
    except SampleError as exc:
        print(f"{opts.mode}: no measurement: {exc}", file=sys.stderr)
        return 1
    finally:
        rmtree_or_raise(scratch, label="publish-commit-copy-cost")
    print(f"mode={opts.mode} sha={sha} samples={opts.samples} (medians)")
    for leg, row in legs.items():
        print(f"{leg}: wall_ms={row['wall_ms']:.1f} process_ms={row['process_ms']:.1f} files_written={row['files']:g}")
    return 0


if __name__ == "__main__":
    from coordinator_core.benchmarks import declare_benchmark_origin

    declare_benchmark_origin()
    raise SystemExit(main())
