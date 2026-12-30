"""Batching and partial credit for the reverify test leg.

The leg's budget is fixed (`test_leg_run.TEST_LEG_MINUTES_BUDGET`) and is never raised to fit a suite. A
target set that cannot finish in it is split into sequential legs (one pytest process per leg, never one
per test), every test that finished before the deadline is credited from `leg_reporter`'s event lines, and
the files that cannot fit are named with their seconds so their owner fixes them.

Durations are recorded per file in the engine's runtime dir (`durations_path`), keyed by repo root from each leg's own reports. A
file with none counts as the mean of those recorded (at least 1 s), or 10 s when there are none, and legs pack to
85% of the time available.

With a `credit` (`leg_credit.LegCredit`), a file that passed whole in an earlier fire on an identical tree is not
rerun.
"""
from __future__ import annotations

import hashlib
import inspect
import json
import os
import re
import shutil
import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Callable, Sequence

from coordinator_core.testing.leg_reporter import RESULTS_ENV

#: invariant: equals `bash_guards._heavy_command_class._SCOPED_PYTEST_MAX_FILES`, the most files a subagent
#: pytest may name; a larger leg is denied by check-test-suite-invocation and runs zero tests.
MAX_FILES_PER_LEG = 12
#: The reporter is loaded by file path in the pytest child: the repo under test need not import `coordinator_core`.
PLUGIN_FILE = str(Path(__file__).with_name("leg_reporter.py"))
#: The share of the time available that a leg is packed to; the rest covers its own preparation.
PACK_SHARE = 0.85
#: Seconds an unrecorded file counts as when the repo has no recorded duration at all.
UNRECORDED_S = 10.0
#: The most seconds held back from a leg's deadline for the tree snapshot that follows it.
MAX_SNAPSHOT_HOLD_S = 30.0


class LegTimeout(subprocess.TimeoutExpired):
    """A deadline expiry carrying `credit`: `collected` (pytest collected a test in any leg), `done` (every finished test event), `unrun` (targets with no
    result), `slow` ([{file, seconds}]: over-cap files, plus the file in flight at the deadline)."""

    credit: dict


def file_of(node: str) -> str:
    return re.split(r"::| > ", node.replace("\\", "/"), maxsplit=1)[0].strip()


def durations_path(cwd: str) -> Path | None:
    """The per-repo durations file in the engine's runtime dir (`breadcrumb.svc_dir`), never under `cwd`: the repo
    under test can be a consumer repo the engine must not write into. None: no cache dir, memory-only."""
    try:
        from coordinator_core.warm import breadcrumb

        key = hashlib.sha1(str(cwd).encode("utf-8", "replace")).hexdigest()[:16]
        return breadcrumb.svc_dir() / "test-leg-durations" / f"{key}.json"
    except Exception:  # noqa: BLE001
        return None


def load_durations(cwd: str) -> dict[str, float]:
    path = durations_path(cwd)
    try:
        raw = json.loads(path.read_text(encoding="utf-8")) if path else {}
    except (OSError, ValueError):
        return {}
    return {k: float(v) for k, v in raw.items() if isinstance(v, (int, float))} if isinstance(raw, dict) else {}


def _save_durations(cwd: str, durations: dict[str, float]) -> None:
    path = durations_path(cwd)
    if path is None:
        return
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(durations, sort_keys=True), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        pass


def _estimator(durations: dict[str, float]) -> Callable[[str], float]:
    """Seconds a file is expected to take, never 0."""
    unrecorded = max(sum(durations.values()) / len(durations), 1.0) if durations else UNRECORDED_S
    return lambda f: max(durations[f], 0.01) if f in durations else unrecorded


def plan_legs(targets: Sequence[str], durations: dict[str, float], cap_s: float, pack_s: float | None = None
              ) -> tuple[list[list[str]], list[dict]]:
    """(legs, slow). A bare file whose recorded duration alone exceeds `cap_s` is `slow` ({file, seconds}) and
    joins no leg. The rest pack first-fit in order: a leg closes when its estimated seconds would pass `pack_s`
    (default `PACK_SHARE` of `cap_s`) or it holds `MAX_FILES_PER_LEG` files. A file over `pack_s` alone gets its
    own leg. Node ids of one file stay together."""
    pack = cap_s * PACK_SHARE if pack_s is None else pack_s
    estimate = _estimator(durations)
    by_file: dict[str, list[str]] = {}
    for t in targets:
        by_file.setdefault(file_of(t), []).append(t)
    legs: list[list[str]] = []
    slow: list[dict] = []
    cur: list[str] = []
    est, files = 0.0, 0
    for f, nodes in by_file.items():
        d = durations.get(f)
        if d is not None and d > cap_s and all(n.replace("\\", "/") == f for n in nodes):
            slow.append({"file": f, "seconds": round(d, 1)})
            continue
        e = estimate(f)
        if cur and (est + e > pack or files >= MAX_FILES_PER_LEG):
            legs.append(cur)
            cur, est, files = [], 0.0, 0
        cur.extend(nodes)
        files += 1
        est += e
    if cur:
        legs.append(cur)
    return legs, slow


def read_events(path: Path) -> list[dict]:
    """Complete event lines; a half-written last line (killed mid-write) is dropped."""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    out = []
    for line in text.splitlines():
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return out


def _tally_events(events: Sequence[dict], now: float) -> dict:
    """done events, ids collected but unfinished, seconds per file (finished tests; the in-flight file's
    elapsed time is added to `spent` and named in `in_flight`)."""
    done = [e for e in events if e.get("k") == "done"]
    finished = {e["id"] for e in done}
    collected = [i for e in events if e.get("k") == "collected" for i in e.get("ids", [])]
    spent: dict[str, float] = {}
    for e in done:
        spent[file_of(e["id"])] = spent.get(file_of(e["id"]), 0.0) + float(e.get("dur") or 0.0)
    running = [e for e in events if e.get("k") == "start" and e["id"] not in finished]
    flying = file_of(running[-1]["id"]) if running else None
    if running and flying:
        spent[flying] = spent.get(flying, 0.0) + max(now - float(running[-1]["t"]), 0.0)
    return {"done": done, "unfinished": [i for i in collected if i not in finished], "collected": bool(collected),
            "spent": spent, "in_flight": flying}


def _record(cwd: str, durations: dict[str, float], spent: dict[str, float], in_flight: str | None) -> None:
    """Fold per-file seconds into the store; the in-flight file is a lower bound and only ever raises a record."""
    if not spent:
        return
    merged = dict(durations)
    for f, s in spent.items():
        merged[f] = max(merged.get(f, 0.0), s) if f == in_flight else s
        merged[f] = round(merged[f], 2)
    _save_durations(cwd, merged)


def _accepts_env(fn: Callable) -> bool:
    """True when `fn` takes a per-child `env` keyword (or `**kwargs`): only such a leg function can run
    concurrently, because its results path then travels per child rather than through `os.environ`."""
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    return "env" in params or any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values())


def worker_cap(n_legs: int) -> int:
    """Concurrent legs: at most the leg count and the box's test-worker cap (`derive_worker_cap`, else half the
    cores); never unbounded, never below 1."""
    try:
        from coordinator_core.install import derive_worker_cap

        box = int(derive_worker_cap.derive_cap())
    except Exception:  # noqa: BLE001
        box = (os.cpu_count() or 2) // 2
    return max(1, min(n_legs, box))


def _snapshot(credit) -> object | None:
    try:
        return credit.snapshot()
    except Exception:  # noqa: BLE001 -- unproven identity only costs a rerun
        return None


def _credited_files(targets: Sequence[str], durations: dict[str, float], credit, snap) -> dict[str, dict]:
    """`{file: entry}` of the bare-file targets to skip. When that is every file, the shortest still runs."""
    by_file: dict[str, list[str]] = {}
    for t in targets:
        by_file.setdefault(file_of(t), []).append(t)
    bare = [f for f, nodes in by_file.items() if all(n.replace("\\", "/") == f for n in nodes)]
    try:
        found = dict(credit.credited(bare, snap))
    except Exception:  # noqa: BLE001
        return {}
    if found and len(found) == len(by_file):
        del found[min(found, key=_estimator(durations))]
    return found


def run_legs(targets: Sequence[str], cwd: str, pytest_fn: Callable, remaining: Callable[[], float],
             cap_s: float, scratch: Path, credit=None) -> tuple[int, list[str], dict]:
    """Run `targets` as legs through `pytest_fn(leg_targets, cwd, seconds_left[, env=])`; (rc, lines, info).

    A `pytest_fn` taking `env` runs the legs concurrently (`worker_cap` workers), each with its own results
    file passed in that `env`, never through `os.environ`. One without it runs them one after another, each
    held to `cap_s / len(legs)`, so an over-long leg cannot starve the rest. Either way a leg that hits its
    deadline is recorded `timed_out` and the others still run.

    `credit` (a `leg_credit.LegCredit`) drops the files it credits and is told of each leg that started pytest;
    each leg's deadline then holds back twice the fire-start snapshot's seconds.

    `info`: `slow` (over-cap files the plan excluded), `legs` (count run), `missing` (requested ids that match no
    collected test), `unchecked` (requested ids no one compared), `batches` (per leg: index, targets, rc, passed, failed, timed_out), `outcomes` ({node id:
    passed, failed, skipped or not-run}; not-run is deselected or collected without a finished event) and
    `credited` (the skipped files' entries). One leg returns pytest's own output untouched. When any leg timed
    out, `LegTimeout` is raised with `credit` for everything that finished, `batches` and `credited` included."""
    durations = load_durations(cwd)
    first_snap, hold, skipped = None, 0.0, {}
    if credit is not None:
        started = time.monotonic()
        first_snap = _snapshot(credit)
        if first_snap is not None:
            hold = min(2 * (time.monotonic() - started), MAX_SNAPSHOT_HOLD_S)
            skipped = _credited_files(targets, durations, credit, first_snap)
    live = [t for t in targets if file_of(t) not in skipped]
    credited = list(skipped.values())
    legs, slow = plan_legs(live, durations, cap_s, pack_s=PACK_SHARE * min(cap_s, remaining()))
    scratch.mkdir(parents=True, exist_ok=True)
    concurrent = len(legs) > 1 and _accepts_env(pytest_fn)
    workers = worker_cap(len(legs)) if concurrent else 1
    share = cap_s / len(legs) if legs else cap_s
    before = first_snap
    record_lock = threading.Lock()
    prior = os.environ.get(RESULTS_ENV)
    paths = [scratch / f"leg-{n}.jsonl" for n in range(len(legs))]

    def one(n: int) -> tuple[int, list[str], subprocess.TimeoutExpired | None]:
        paths[n].unlink(missing_ok=True)
        seconds = remaining() - hold
        if not (concurrent or len(legs) == 1):
            seconds = min(seconds, share)
        try:
            if _accepts_env(pytest_fn):
                rc, lines = pytest_fn(legs[n], cwd, seconds, env={**os.environ, RESULTS_ENV: str(paths[n])})
            else:
                os.environ[RESULTS_ENV] = str(paths[n])
                rc, lines = pytest_fn(legs[n], cwd, seconds)
            result = rc, lines, None
        except subprocess.TimeoutExpired as exc:
            result = 124, [], exc
        if first_snap is not None and seconds > 0:
            record(n, result[0], result[2] is not None)
        return result

    def record(n: int, rc: int, timed_out: bool) -> None:
        """Snapshot after leg `n` and record it. One worker chains each leg's `before` to the previous `after`."""
        nonlocal before
        after = _snapshot(credit)
        with record_lock:
            try:
                credit.record(legs[n], read_events(paths[n]), rc, timed_out, before, after)
            except Exception:  # noqa: BLE001 -- a failed record only costs a rerun
                pass
            if workers == 1:
                before = after

    try:
        if concurrent:
            with ThreadPoolExecutor(max_workers=workers) as pool:
                results = list(pool.map(one, range(len(legs))))
        else:
            results = [one(n) for n in range(len(legs))]
    finally:
        if prior is None:
            os.environ.pop(RESULTS_ENV, None)
        else:
            os.environ[RESULTS_ENV] = prior
    try:
        all_done: list[dict] = []
        spent: dict[str, float] = {}
        any_collected = False
        missing: list[str] = []
        unchecked: list[str] = []
        batches: list[dict] = []
        unrun: list[str] = []
        flying: list[dict] = []
        first_timeout: subprocess.TimeoutExpired | None = None
        not_run: list[str] = []
        for n, (rc, _lines, exc) in enumerate(results):
            events = read_events(paths[n])
            t = _tally_events(events, time.time())
            missing += [i for e in events if e.get("k") == "missing" for i in e.get("ids", [])]
            unchecked += [i for e in events if e.get("k") == "unchecked" for i in e.get("ids", [])]
            not_run += t["unfinished"]
            not_run += [i for e in events if e.get("k") == "deselected" for i in e.get("ids", [])]
            any_collected = any_collected or t["collected"]
            all_done.extend(t["done"])
            spent.update(t["spent"])
            batches.append({"index": n, "targets": list(legs[n]), "rc": rc,
                            "passed": sum(1 for e in t["done"] if e["outcome"] == "passed"),
                            "failed": sum(1 for e in t["done"] if e["outcome"] == "failed"),
                            "timed_out": exc is not None})
            if exc is not None:
                first_timeout = first_timeout or exc
                unfinished_files = {file_of(i) for i in t["unfinished"]}
                unrun += [x for x in legs[n] if not t["collected"] or file_of(x) in unfinished_files]
                if t["in_flight"]:
                    flying.append({"file": t["in_flight"], "seconds": round(spent[t["in_flight"]], 1)})
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    if first_timeout is not None:
        _record(cwd, durations, spent, flying[0]["file"] if flying else None)
        err = LegTimeout(first_timeout.cmd, first_timeout.timeout)
        err.credit = {"done": all_done, "unrun": unrun, "slow": [*slow, *flying], "collected": any_collected,
                      "batches": batches, "credited": credited}
        raise err from first_timeout
    _record(cwd, durations, spent, None)
    outcomes = dict.fromkeys(not_run, "not-run")
    for e in all_done:
        # A test finished twice (a rerun plugin, or targets overlapping across legs) never loses a failure.
        if outcomes.get(e["id"]) != "failed":
            outcomes[e["id"]] = e["outcome"]
    info = {"slow": slow, "legs": len(legs), "batches": batches, "missing": missing, "unchecked": unchecked,
            "outcomes": outcomes, "credited": credited}
    outs = [(rc, lines) for rc, lines, _ in results]
    if not outs:
        return 5, [], info
    if len(outs) == 1:
        return outs[0][0], outs[0][1], info
    rcs = [r for r, _ in outs]
    rc = next((r for r in rcs if r not in (0, 5)), 0 if 0 in rcs else 5)
    passed = sum(1 for e in all_done if e["outcome"] == "passed")
    failed = sum(1 for e in all_done if e["outcome"] == "failed")
    return rc, [*(ln for _, ls in outs for ln in ls), f"{passed} passed, {failed} failed in 0s"], info


def credit_fields(credit: dict) -> dict:
    """Result fields for a leg that hit its deadline: counts of what finished, `failing` with detail,
    `unrun_targets`, `slow_targets`. `tests_run` is never 0 when a test finished."""
    done = credit["done"]
    failed = [e for e in done if e["outcome"] == "failed"]
    return {
        "tests_run": sum(1 for e in done if e["outcome"] in ("passed", "failed")),
        "tests_failed": len(failed),
        "failing": [e["id"] for e in failed],
        "failing_detail": [{"node_id": e["id"], "message": (e.get("msg") or "failed before the deadline").strip()}
                           for e in failed],
        "unrun_targets": list(dict.fromkeys(credit["unrun"])),
        "slow_targets": credit["slow"],
        "batches": credit.get("batches", []),
    }
