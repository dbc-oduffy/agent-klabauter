"""Cost of `dispatch.clearable_runs` over a repo's whole `state/warp`, with and without the journal step.

Read-only. ``before`` replaces the journal step with "nothing held"; ``delivered`` runs the check as it is. Both
run this source tree's code, not the installed engine. Prints one JSON line per variant for the paged handler
(process time is this process plus its children; children read 0 on Windows) and one per variant for a single
library `clearable_runs(root)` call, each in its own process so its peak memory is its own.
`--assert-under-ms` fails on the worst delivered page; the library figures are never asserted."""

from __future__ import annotations

import argparse
import json
import os
import platform
import statistics
import subprocess
import sys
import time
from collections import Counter
from pathlib import Path
from typing import Optional

from coordinator_core.benchmarks import declare_benchmark_origin
from coordinator_core.git.run import run_git
from coordinator_core.ops.dispatch_emit import run_clearable
from coordinator_core.win_portability import no_console_creationflags

VARIANTS = ("before", "delivered")


def _use(variant: str, delivered) -> None:
    nothing_held = lambda *_a, **_k: run_clearable.Verdict(True, run_clearable.CLEARABLE)  # noqa: E731
    run_clearable._journal_verdict = nothing_held if variant == "before" else delivered


def _cpu_seconds() -> float:
    usage = os.times()
    return time.process_time() + usage.children_user + usage.children_system


def _page(root: Path, after: Optional[str]) -> dict:
    params = {"detail": True, **({"after": after} if after else {})}
    reply = run_clearable._handler(params, repo_root=root)
    if not reply.get("ok"):
        raise RuntimeError(reply.get("error"))
    return reply


def _paged(root: Path) -> dict:
    """Page the handler over every run, counting each page's process time and git processes."""
    spawned: list = []
    real_popen = subprocess.Popen

    class _Counting(real_popen):
        def __init__(self, argv, *args, **kwargs) -> None:
            head = argv if isinstance(argv, str) else argv[0]
            if Path(str(head)).name.lower().startswith("git"):
                spawned.append(argv)
            super().__init__(argv, *args, **kwargs)

    times: list = []
    git_per_page: list = []
    counts: Counter = Counter()
    held: list = []
    clearable = examined = 0
    after = None
    subprocess.Popen = _Counting
    try:
        while True:
            seen, started = len(spawned), _cpu_seconds()
            reply = _page(root, after)
            times.append((_cpu_seconds() - started) * 1000)
            git_per_page.append(len(spawned) - seen)
            counts.update(reply["held_counts"])
            held.extend(reply["held"])
            clearable += len(reply["clearable"])
            examined += reply["examined"]
            after = reply["next_after"]
            if after is None:
                break
    finally:
        subprocess.Popen = real_popen
    return {
        "pages": len(times),
        "examined": examined,
        "median_ms": round(statistics.median(times), 1),
        "worst_ms": round(max(times), 1),
        "git_per_page_max": max(git_per_page),
        "git_total": sum(git_per_page),
        "clearable": clearable,
        "held_counts": dict(sorted(counts.items())),
        "held": held,
    }


def _ignored_only(root: Path, held: list) -> Optional[int]:
    """Runs held on uncommitted edits whose every path git ignores; None when git cannot answer."""
    edits = [h["paths"] for h in held if h["reason"] == run_clearable.UNCOMMITTED_EDIT]
    paths = sorted({p for paths in edits for p in paths})
    if not paths:
        return 0
    done = run_git(
        ["-C", str(root), "--no-optional-locks", "check-ignore", "-z", "--stdin"],
        input=b"".join(p.encode("utf-8", "surrogateescape") + b"\0" for p in paths),
        binary=True,
        timeout=60,
    )
    if done.returncode not in (0, 1):
        return None
    ignored = {raw.decode("utf-8", "surrogateescape") for raw in done.stdout_bytes.split(b"\0") if raw}
    return sum(1 for paths in edits if all(p in ignored for p in paths))


def _peak_bytes() -> Optional[int]:
    if os.name != "nt":
        import resource

        peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        return peak if sys.platform == "darwin" else peak * 1024
    import ctypes

    from coordinator_core.bash_guards._host_probe import _MemoryCounters

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.GetCurrentProcess.restype = ctypes.c_void_p
    kernel32.K32GetProcessMemoryInfo.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32]
    counters = _MemoryCounters()
    counters.cb = ctypes.sizeof(_MemoryCounters)
    if not kernel32.K32GetProcessMemoryInfo(kernel32.GetCurrentProcess(), ctypes.byref(counters), counters.cb):
        return None
    return int(counters.PeakWorkingSetSize)


def _library(root: Path) -> dict:
    started = _cpu_seconds()
    verdicts = run_clearable.clearable_runs(root)
    elapsed = _cpu_seconds() - started
    peak = _peak_bytes()
    return {
        "runs": len(verdicts),
        "process_ms": round(elapsed * 1000, 1),
        "peak_mb": None if peak is None else round(peak / (1024 * 1024), 1),
    }


def _library_child(root: Path, variant: str) -> dict:
    done = subprocess.run(
        [sys.executable, "-m", __spec__.name, "--repo", str(root), "--library", variant],
        capture_output=True,
        text=True,
        timeout=600,
        cwd=str(Path(__file__).resolve().parents[2]),
        **no_console_creationflags(),
    )
    if done.returncode != 0:
        return {"error": done.stderr.strip()[-500:]}
    return json.loads(done.stdout.strip().splitlines()[-1])


def main(argv: Optional[list] = None) -> int:
    declare_benchmark_origin()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True, help="worktree root whose state/warp is measured")
    parser.add_argument("--assert-under-ms", type=float, help="fail when the worst delivered page is not under this")
    parser.add_argument("--library", choices=VARIANTS, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    root = Path(args.repo).resolve()
    delivered = run_clearable._journal_verdict

    if args.library:
        _use(args.library, delivered)
        print(json.dumps(_library(root)))
        return 0

    print(json.dumps({"host": platform.node(), "system": platform.system(), "python": platform.python_version()}))
    results: dict = {}
    try:
        _page(root, None)  # untimed: imports and object caches
        for variant in VARIANTS:
            _use(variant, delivered)
            results[variant] = _paged(root)
    finally:
        run_clearable._journal_verdict = delivered
    for variant, result in results.items():
        held = result.pop("held")
        result["held_on_ignored_paths_only"] = _ignored_only(root, held)
        print(json.dumps({"form": "paged", "variant": variant, **result}))
    for variant in VARIANTS:
        print(json.dumps({"form": "library", "variant": variant, **_library_child(root, variant)}))

    worst = results["delivered"]["worst_ms"]
    if args.assert_under_ms is not None and worst >= args.assert_under_ms:
        print(f"FAIL: worst delivered page {worst} ms is not under {args.assert_under_ms} ms")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
