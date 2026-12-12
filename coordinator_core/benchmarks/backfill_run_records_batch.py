"""Process time and spawns of one `ceremony.commit_v2` named-path commit of N untracked run dirs.

Fixture: a fresh repo under `paths.scratch_root` (unset is a refusal naming the key) holding a seed
commit and N synthetic run dirs, `state/warp/<run_id>/`, of FILES_PER_RUN untracked files each. One
`commit_v2._handler` call names every file of the N dirs. `process_ms` is this process's
`time.process_time()` across the call plus every descendant (`commit_leg_profile._ChildMeter`);
`spawns` counts `subprocess.Popen` constructions inside the call. Wall clock is never recorded.

    python coordinator_core/benchmarks/backfill_run_records_batch.py [--sizes 1,10,50]

Then a witness-scale full path (about 600 dirs, 31,000 files): per discovery strategy (`windowed`: one
`git ls-files --others` over the next K run dirs; `full_listing`: one listing of `state/warp`, first K
dirs) discovery + selection + one commit, K the largest size under the bar.

Prints one JSON object per size, then per strategy, then `{"largest_under_bar": N|null, "bar_ms": 500}`
and `{"full_path_strategies_under_bar": [...], "window": K}`.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
import uuid
from pathlib import Path

_REPO = Path(__file__).resolve().parents[2]
if str(_REPO) not in sys.path:
    sys.path.insert(0, str(_REPO))

from coordinator_core.benchmarks import declare_benchmark_origin, fixture_settings_home  # noqa: E402
from coordinator_core.benchmarks.commit_leg_profile import _ChildMeter  # noqa: E402
from coordinator_core.git.run import run_git  # noqa: E402

SELF = "6a11f111-0000-4000-8000-0000000000c6"
SIZES = (1, 10, 50)
FILES_PER_RUN = 50
WITNESS_DIRS = 600
WITNESS_FILES_PER_RUN = 52
BAR_MS = 500.0
SCRATCH_KEY = "paths.scratch_root"


def _git(repo: Path, *args: str) -> None:
    result = run_git(list(args), cwd=str(repo))
    if result.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed rc={result.returncode}: {result.stderr.strip()}")


def _write(repo: Path, rel: str, text: str) -> None:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="")


def resolve_scratch_root() -> Path:
    """`paths.scratch_root`; unset raises a RuntimeError naming the key."""
    from coordinator_core import run_scratch

    value = run_scratch.configured(SCRATCH_KEY)
    if not value:
        raise RuntimeError(f"{SCRATCH_KEY} is unset; set it in the settings home before running this benchmark")
    return Path(value)


def build_fixture(parent: Path, run_dirs: int) -> tuple:
    """A seeded repo under `parent` with `run_dirs` untracked run dirs; returns `(repo, commit_v2 params)`."""
    from coordinator_core.session import core as session_core

    repo = parent / ("brb-" + uuid.uuid4().hex[:10])
    repo.mkdir(parents=True)
    _git(repo, "init", "-q")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "t")
    _git(repo, "config", "commit.gpgsign", "false")
    _write(repo, "README.md", "seed\n")
    _git(repo, "add", ".")
    _git(repo, "commit", "-q", "-m", "seed")
    os.environ["COORDINATOR_SESSION_ID"] = SELF
    os.environ.pop("CLAUDE_SESSION_ID", None)
    os.environ.pop("CLAUDE_CODE_SESSION_ID", None)
    session_core.init(SELF, cwd=str(repo))
    paths = []
    for i in range(run_dirs):
        run_id = f"ask-20261128T000000-{i:06x}"
        for j in range(FILES_PER_RUN):
            rel = f"state/warp/{run_id}/f{j:02d}.md"
            _write(repo, rel, f"run {i} file {j}\n" * 8)
            paths.append(rel)
    return repo, {"paths": paths, "message": f"backfill batch of {run_dirs}\n\nSession-Id: {SELF}\n"}


def _metered(fn) -> tuple:
    """`(fn(), {process_ms, own_ms, children_ms, spawns})`: own plus descendant process time and Popen count."""
    from coordinator_core.telemetry import spawn_counter

    spawned = [0]
    real_init = subprocess.Popen.__init__

    def counting_init(self, *a, **k) -> None:
        spawned[0] += 1
        return real_init(self, *a, **k)

    meter = _ChildMeter()
    bumps0 = spawn_counter.spawn_count()
    subprocess.Popen.__init__ = counting_init
    try:
        meter.start()
        t0 = time.process_time()
        out = fn()
        own_ms = (time.process_time() - t0) * 1000.0
        children_ms = meter.stop_ms()
    finally:
        subprocess.Popen.__init__ = real_init
    return out, {
        "process_ms": round(own_ms + children_ms, 3),
        "own_ms": round(own_ms, 3),
        "children_ms": children_ms,
        "spawns": max(spawned[0], spawn_counter.spawn_count() - bumps0),
    }


def _landed(repo: Path, paths: list) -> bool:
    """True when every named path is tracked and clean after the commit."""
    status = run_git(["status", "--porcelain", "--", "state/warp"], cwd=str(repo))
    return status.returncode == 0 and not status.stdout.strip()


def measure(repo: Path, params: dict) -> dict:
    """One `commit_v2._handler` call: process time, spawns, and whether the named paths landed clean."""
    from coordinator_core.ops.ceremony import commit_v2

    out, meas = _metered(lambda: commit_v2._handler(params, repo_root=repo / ".git"))
    meas["committed"] = out.get("committed") is True and _landed(repo, params["paths"])
    return meas


def discover_windowed(repo: Path, window: int) -> list:
    """Next `window` run dirs by name, then ONE `git ls-files --others --exclude-standard` over just those dirs."""
    dirs = sorted(p.name for p in (repo / "state" / "warp").iterdir() if p.is_dir())[:window]
    res = run_git(
        ["ls-files", "--others", "--exclude-standard", "-z", "--", *[f"state/warp/{d}" for d in dirs]],
        cwd=str(repo),
    )
    return [p for p in res.stdout.split("\0") if p]


def discover_full(repo: Path, window: int) -> list:
    """ONE `git ls-files --others --exclude-standard -- state/warp` over the whole tree, then the first `window` run dirs."""
    res = run_git(["ls-files", "--others", "--exclude-standard", "-z", "--", "state/warp"], cwd=str(repo))
    by_dir: dict = {}
    for p in (p for p in res.stdout.split("\0") if p):
        by_dir.setdefault(p.split("/")[2], []).append(p)
    return [p for d in sorted(by_dir)[:window] for p in by_dir[d]]


DISCOVERERS = {"windowed": discover_windowed, "full_listing": discover_full}


def run_full_path(parent: Path, run_dirs: int, window: int, files_per_run: int) -> list:
    """Per discovery strategy: discovery + selection + one commit over a fresh `run_dirs`-dir fixture."""
    from coordinator_core.ops.ceremony import commit_v2

    global FILES_PER_RUN
    saved, FILES_PER_RUN = FILES_PER_RUN, files_per_run
    try:
        out = []
        for name, discover in DISCOVERERS.items():
            repo, params = build_fixture(parent, run_dirs)

            def one() -> dict:
                paths = discover(repo, window)
                p = {"paths": paths, "message": params["message"]}
                return {"files": len(paths), "result": commit_v2._handler(p, repo_root=repo / ".git")}

            res, meas = _metered(one)
            left = run_git(["ls-files", "--others", "--exclude-standard", "--", "state/warp"], cwd=str(repo))
            meas.update(
                strategy=name,
                run_dirs=run_dirs,
                window=window,
                files=res["files"],
                committed=res["result"].get("committed") is True,
                untracked_remaining=len([p for p in left.stdout.split("\n") if p]),
                under_bar=meas["process_ms"] < BAR_MS,
            )
            out.append(meas)
            shutil.rmtree(repo, ignore_errors=True)
        return out
    finally:
        FILES_PER_RUN = saved


def run_size(parent: Path, run_dirs: int) -> dict:
    repo, params = build_fixture(parent, run_dirs)
    res = measure(repo, params)
    res.update(run_dirs=run_dirs, files=len(params["paths"]), under_bar=res["process_ms"] < BAR_MS)
    return res


def largest_under_bar(results: list) -> int | None:
    ok = [r["run_dirs"] for r in results if r["committed"] and r["under_bar"]]
    return max(ok) if ok else None


def main(argv: list | None = None) -> int:
    declare_benchmark_origin()
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--sizes", default=",".join(str(s) for s in SIZES))
    ap.add_argument("--witness-dirs", type=int, default=WITNESS_DIRS, help="full-path fixture run dirs; 0 skips")
    ap.add_argument("--witness-files", type=int, default=WITNESS_FILES_PER_RUN)
    ap.add_argument("--window", type=int, default=0, help="run dirs per batch for the full path; 0 = largest under bar")
    args = ap.parse_args(argv)
    sizes = [int(s) for s in args.sizes.split(",") if s]
    try:
        scratch = resolve_scratch_root()
    except RuntimeError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    from coordinator_core.temp_layout import mkdtemp_in

    scratch.mkdir(parents=True, exist_ok=True)
    base = mkdtemp_in("backfill-batch-", scratch)
    results = []
    try:
        with fixture_settings_home(base):
            for size in sizes:
                res = run_size(base, size)
                results.append(res)
                print(json.dumps(res, sort_keys=True))
            cap = largest_under_bar(results)
            full = []
            window = args.window or cap
            if args.witness_dirs and window:
                full = run_full_path(base, args.witness_dirs, window, args.witness_files)
                for res in full:
                    print(json.dumps(res, sort_keys=True))
    finally:
        shutil.rmtree(base, ignore_errors=True)
    ok_full = [r["strategy"] for r in full if r["committed"] and r["under_bar"]]
    print(json.dumps({"largest_under_bar": largest_under_bar(results), "bar_ms": BAR_MS}))
    print(json.dumps({"full_path_strategies_under_bar": ok_full, "window": window}))
    return 0 if all(r["committed"] for r in results) and all(r["committed"] for r in full) else 1


if __name__ == "__main__":
    raise SystemExit(main())
