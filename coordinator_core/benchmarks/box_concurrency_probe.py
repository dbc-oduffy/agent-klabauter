"""Measure whether independent suite runs overlap on this box through the default `with-suite-mutex`.

Runs `with-suite-mutex -- <workload>` (default invocation, no extra flags) for three pairs, each
under its own throwaway settings home so the box's real lock and ledgers are never touched:
  cross_repo   a Agent-Klabauter run and a DoE run started at the same instant;
  same_tree    two runs in one worktree;
  shortage     a cross-repo pair where one job type has a recorded peak far above any headroom.
Each pair reports `overlap_s` (wall-clock interval intersection of the two workloads), `exit_codes`,
`wait_rows` (capacity_admit refusal rows in that pair's home) and the wrapper's refusal lines.
The DoE root resolves from the settings-home registry key `DOE_REPO_KEY`; an absent key is a typed
`DoeRepoKeyMissing` naming it. Runs as `python coordinator_core/benchmarks/box_concurrency_probe.py
[--json] [--hold-s S]`; exits 0 with the report, 2 when the DoE key is absent.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Callable, Optional, Sequence

if __package__ in (None, ""):
    sys.path.insert(0, os.fspath(Path(__file__).resolve().parents[2]))

DOE_REPO_KEY = "repos.content_root"
WRAPPER = Path(__file__).resolve().parents[2] / "coordinator" / "bin" / "with-suite-mutex"
SHORTAGE_RAM_MB = 10**9
_SHORT_COLLECTION = "probe-shortage"
_PAIR_TIMEOUT_S = 180.0
_WORKLOAD = (
    "import sys,time;p=sys.argv[1];h=float(sys.argv[2]);"
    "open(p,'w').write(repr(time.time()));time.sleep(h);"
    "open(p,'a').write(' '+repr(time.time()))"
)


class DoeRepoKeyMissing(RuntimeError):
    """The settings-home registry holds no usable DoE repo root; ``key`` names the missing key."""

    def __init__(self, key: str) -> None:
        super().__init__(f"registry key {key!r} is absent or not a directory; the DoE repo root cannot be resolved")
        self.key = key


def resolve_content_root(registry_get: Optional[Callable[[str], Optional[str]]] = None) -> Path:
    """The DoE repo root from ``DOE_REPO_KEY``; raises ``DoeRepoKeyMissing`` when absent or not a directory."""
    if registry_get is None:
        from coordinator_core.machine_resolver import registry_get as _get

        registry_get = _get
    raw = registry_get(DOE_REPO_KEY)
    if not raw or not Path(raw).is_dir():
        raise DoeRepoKeyMissing(DOE_REPO_KEY)
    return Path(raw)


def agent_klabauter_root() -> Path:
    return Path(__file__).resolve().parents[2]


def overlap_seconds(a: Sequence[float], b: Sequence[float]) -> float:
    """Length of the intersection of intervals ``a`` and ``b`` (start, end); 0.0 when disjoint."""
    return max(0.0, min(a[1], b[1]) - max(a[0], b[0]))


def _read_interval(stamp: Path) -> Optional[tuple[float, float]]:
    try:
        parts = stamp.read_text(encoding="utf-8").split()
        return (float(parts[0]), float(parts[1])) if len(parts) == 2 else None
    except (OSError, ValueError):
        return None


def suite_job_type(root: Path, collection: str) -> str:
    """The ``job_peaks`` key the wrapper books ``collection`` under for the worktree at ``root``.

    Delegates to ``suite_admission`` so the shortage pair seeds the exact key the wrapper looks up;
    a base build without ``suite_admission`` has no per-collection admission, so the legacy form stands.
    """
    try:
        from coordinator_core.testing import suite_admission
    except ImportError:
        return f"suite:{root.resolve().as_posix().lower()}:{collection}"
    return suite_admission.job_type(suite_admission.resource_key(root), collection)


def _launch(wrapper: Path, root: Path, collection: str, stamp: Path, hold_s: float, home: Path) -> subprocess.Popen:
    from coordinator_core.win_portability import no_console_creationflags

    env = {**os.environ, "COORDINATOR_SETTINGS_HOME": os.fspath(home)}
    cmd = [
        sys.executable, os.fspath(wrapper), "--collection", collection, "--owner-label", collection,
        "--", sys.executable, "-c", _WORKLOAD, os.fspath(stamp), str(hold_s),
    ]
    return subprocess.Popen(
        cmd, cwd=os.fspath(root), env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, **no_console_creationflags(),
    )


def run_pair(
    name: str,
    roots: tuple[Path, Path],
    hold_s: float,
    *,
    wrapper: Path = WRAPPER,
    shortage: bool = False,
    timeout_s: float = _PAIR_TIMEOUT_S,
) -> dict:
    """Start the two runs back to back under a fresh settings home and report the pair.

    ``{pair, overlap_s, exit_codes, wait_rows, refusal_lines}``; ``overlap_s`` is None when either
    workload never stamped an interval (it did not run).
    """
    from coordinator_core.group_em import capacity_admit, job_peaks

    with tempfile.TemporaryDirectory(prefix=f"box-concurrency-{name}-") as tmp:
        home = Path(tmp) / "settings-home"
        home.mkdir()
        collections = (f"probe-{name}-a", f"probe-{name}-b")
        if shortage:
            collections = (_SHORT_COLLECTION + "-a", _SHORT_COLLECTION + "-b")
            for root, coll in zip(roots, collections):
                job_peaks.record(suite_job_type(root, coll), {"ram_mb": SHORTAGE_RAM_MB}, home)
        stamps = [Path(tmp) / "a.stamp", Path(tmp) / "b.stamp"]
        procs = [_launch(wrapper, r, c, s, hold_s, home) for r, c, s in zip(roots, collections, stamps)]
        deadline = time.monotonic() + timeout_s
        exit_codes: list[Optional[int]] = []
        stderrs: list[str] = []
        for p in procs:
            try:
                _, err = p.communicate(timeout=max(1.0, deadline - time.monotonic()))
                exit_codes.append(p.returncode)
            except subprocess.TimeoutExpired:
                p.kill()
                _, err = p.communicate()
                exit_codes.append(None)
            stderrs.append(err or "")
        intervals = [_read_interval(s) for s in stamps]
        first, second = intervals
        overlap = overlap_seconds(first, second) if first is not None and second is not None else None
        refusals = [ln for err in stderrs for ln in err.splitlines() if "REFUSED" in ln or "short" in ln]
        return {
            "pair": name,
            "overlap_s": None if overlap is None else round(overlap, 3),
            "exit_codes": exit_codes,
            "wait_rows": capacity_admit.read_waits(home),
            "refusal_lines": refusals,
        }


def probe(hold_s: float = 4.0, *, content_root: Optional[Path] = None, wrapper: Path = WRAPPER) -> dict:
    """The three-pair report; ``cross_repo_overlap_s`` and ``same_tree_overlap_s`` are the headline figures."""
    agent_klabauter = agent_klabauter_root()
    doe = content_root if content_root is not None else resolve_content_root()
    pairs = [
        run_pair("cross_repo", (agent_klabauter, doe), hold_s, wrapper=wrapper),
        run_pair("same_tree", (agent_klabauter, agent_klabauter), hold_s, wrapper=wrapper),
        run_pair("shortage", (agent_klabauter, doe), hold_s, wrapper=wrapper, shortage=True),
    ]
    by_name = {p["pair"]: p for p in pairs}
    return {
        "hold_s": hold_s,
        "cross_repo_overlap_s": by_name["cross_repo"]["overlap_s"],
        "same_tree_overlap_s": by_name["same_tree"]["overlap_s"],
        "shortage_overlap_s": by_name["shortage"]["overlap_s"],
        "pairs": pairs,
    }


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--json", action="store_true", help="print the report as JSON (the default output)")
    parser.add_argument("--hold-s", type=float, default=4.0, help="seconds each workload holds its interval")
    args = parser.parse_args(argv)
    try:
        report = probe(args.hold_s)
    except DoeRepoKeyMissing as exc:
        print(json.dumps({"error": "doe_repo_key_missing", "key": exc.key, "message": str(exc)}))
        return 2
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    from coordinator_core.benchmarks import declare_benchmark_origin

    declare_benchmark_origin()
    sys.exit(main())
