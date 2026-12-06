"""Engine-owned supervisor stop of a run's headless workflow fire.

`workflow.cancel` calls `stop_run_fires`: it finds the run's fire records (`staged_stall.fire_records_for_run`),
verifies each recorded driver PID is still that fire's driver, then ends its process tree leaf-first with the
driver last. This is the engine stopping its own spawned child, not a user kill by name, port or tree; it runs
in-process through psutil with no shell and no taskkill.

Identity is argv plus creation time: a PID whose command line is not
`-m coordinator_core.ops.workflow_fire.headless --record <that record>`, or whose creation time differs from the
record's `pid_birth`, is some other process and is never touched.
"""

from __future__ import annotations

import os
import time
from pathlib import Path
from typing import Any, Optional

DRIVER_MODULE = "coordinator_core.ops.workflow_fire.headless"
BIRTH_TOLERANCE_S = 1.0
# One total grace for every tree level so a deep tree stays inside the cancel op's 500ms budget.
GRACE_BUDGET_S = 0.3
MAX_PASSES = 3


def _same_path(a: str, b: str) -> bool:
    return os.path.normcase(os.path.normpath(a)) == os.path.normcase(os.path.normpath(b))


def _is_fire_driver(argv: list, record_path: Path) -> bool:
    if DRIVER_MODULE not in argv or "--record" not in argv:
        return False
    at = argv.index("--record") + 1
    return at < len(argv) and _same_path(str(argv[at]), str(record_path))


def _birth(ps: Any, proc: Any) -> Optional[float]:
    try:
        return proc.create_time()
    except (ps.NoSuchProcess, ps.AccessDenied):
        return None


def _alive(ps: Any, pid: int, born: Optional[float]) -> bool:
    """True unless `pid` is verifiably gone or now another process (create_time differs from `born`)."""
    if not ps.pid_exists(pid):
        return False
    try:
        now = ps.Process(pid).create_time()
    except ps.NoSuchProcess:
        return False
    except ps.AccessDenied:
        return True
    return born is None or abs(now - born) <= BIRTH_TOLERANCE_S


def _ppid(ps: Any, proc: Any) -> Optional[int]:
    try:
        return proc.ppid()
    except (ps.NoSuchProcess, ps.AccessDenied):
        return None


def _depths(procs: list, root_pid: int, ps: Any) -> dict:
    """pid -> distance from the driver, over `procs` (a recursive child listing)."""
    ppid = {p.pid: _ppid(ps, p) for p in procs}
    out = {}
    for p in procs:
        depth, cur = 1, p.pid
        while ppid.get(cur) not in (root_pid, None) and depth < 64:
            cur = ppid[cur]
            depth += 1
        out[p.pid] = depth
    return out


def _admitted(kids: list, root_pid: int, root_born: float, births: dict, ppids: dict, known: set = frozenset()) -> set:
    """Pids of `kids` verifiably descended from the driver: born no earlier than it (and than their parent),
    and a ppid chain through other admitted kids or `known` (already-admitted earlier passes) that ends at the
    driver (or at an unreadable ppid)."""
    ok: set = set()
    for p in kids:
        born = births.get(p.pid)
        if born is None or born < root_born - BIRTH_TOLERANCE_S:
            continue
        ok.add(p.pid)
    changed = True
    while changed:
        changed = False
        for pid in list(ok):
            parent = ppids.get(pid)
            if parent is None or parent == root_pid:
                continue
            if (parent not in ok and parent not in known) or births.get(parent, 0) > births[pid] + BIRTH_TOLERANCE_S:
                ok.discard(pid)
                changed = True
    return ok


def _end(ps: Any, procs: list, ended: set) -> list:
    """Terminate `procs`, then kill what outlives the shared grace; returns the survivors.
    Adds to `ended` each pid that was running when this call signalled it."""
    for p in procs:
        if not ps.pid_exists(p.pid):
            continue
        try:
            p.terminate()
            ended.add(p.pid)
        except ps.NoSuchProcess:
            pass
        except ps.AccessDenied:
            ended.add(p.pid)
    _, alive = ps.wait_procs(procs, timeout=GRACE_BUDGET_S)
    for p in alive:
        try:
            p.kill()
        except (ps.NoSuchProcess, ps.AccessDenied):
            pass
    if alive:
        _, alive = ps.wait_procs(alive, timeout=GRACE_BUDGET_S)
    return list(alive)


def _custody_artifacts(record_path: Path, record: dict) -> Optional[Path]:
    artifact_dir = record.get("artifact_dir")
    if isinstance(artifact_dir, str) and artifact_dir:
        candidate = Path(artifact_dir)
        if (candidate / "custody-owner.json").is_file() or record.get("qualified_fire"):
            return candidate
    fire_id = record.get("fire_id") or record_path.stem
    candidate = record_path.parent / "headless" / str(fire_id)
    if (candidate / "custody-owner.json").is_file():
        return candidate
    return None


def stop_fire(record_path: Path, record: dict, ps: Any = None) -> dict:
    """Stop one fire. `{"stopped": [pids], "survivors": [pids], "skipped": reason|None}`."""
    custody_dir = _custody_artifacts(record_path, record) if ps is None else None
    if ps is None:
        import psutil as ps
    pid, birth = record.get("pid"), record.get("pid_birth")
    out: dict = {"stopped": [], "survivors": [], "skipped": None}

    def _finish_with_custody() -> dict:
        if custody_dir is not None:
            from dataclasses import asdict
            from coordinator_core.ops.workflow_fire.issued_deadline import reconcile_issued_fire

            witness = reconcile_issued_fire(custody_dir, record_path)
            if witness is not None:
                out["terminal_witness"] = {
                    "fire": asdict(witness.fire),
                    "outcome": witness.outcome,
                    "evidence": witness.evidence,
                }
                if witness.verified:
                    out["skipped"] = None
                elif not out["survivors"]:
                    out["survivors"].append(-1)
        return out

    if not isinstance(pid, int) or isinstance(pid, bool) or pid <= 1:
        out["skipped"] = "record names no driver pid"
        return _finish_with_custody()
    try:
        driver = ps.Process(pid)
        argv = list(driver.cmdline())
        created = driver.create_time()
    except ps.NoSuchProcess:
        out["skipped"] = "driver not running"
        return _finish_with_custody()
    except ps.AccessDenied:
        out["survivors"].append(pid)
        out["skipped"] = "driver identity unreadable"
        return _finish_with_custody()
    if not _is_fire_driver(argv, record_path):
        out["skipped"] = "pid is not this fire's driver (argv mismatch)"
        return _finish_with_custody()
    if not isinstance(birth, (int, float)) or abs(created - birth) > BIRTH_TOLERANCE_S:
        out["skipped"] = "pid is not this fire's driver (creation time mismatch)"
        return _finish_with_custody()
    seen: set = set()
    refused: set = set()
    ended: set = set()
    births: dict = {pid: created}
    for _ in range(MAX_PASSES):
        try:
            kids = [c for c in driver.children(recursive=True) if c.pid not in seen and c.pid not in refused]
        except (ps.NoSuchProcess, ps.AccessDenied):
            break
        if not kids:
            break
        kid_births = {c.pid: _birth(ps, c) for c in kids}
        ppids = {c.pid: _ppid(ps, c) for c in kids}
        ok = _admitted(kids, pid, created, {**births, **kid_births}, ppids, seen)
        refused.update(c.pid for c in kids if c.pid not in ok)
        kids = [c for c in kids if c.pid in ok]
        for c in kids:
            births.setdefault(c.pid, kid_births[c.pid])
        depth = _depths(kids, pid, ps)
        for level in sorted(set(depth.values()), reverse=True):
            _end(ps, [c for c in kids if depth[c.pid] == level], ended)
            seen.update(c.pid for c in kids if depth[c.pid] == level)
    _end(ps, [driver], ended)
    out["survivors"] = sorted(p for p, b in births.items() if _alive(ps, p, b))
    out["stopped"] = sorted(p for p in ended if p not in out["survivors"])
    out["refused"] = sorted(refused)
    return _finish_with_custody()


def stop_run_fires(repo_root: Path, run_id: str, ps: Any = None) -> dict:
    """Stop every live fire of `run_id`. `{"stopped": [pids], "survivors": [pids]}`."""
    from coordinator_core.ops.dispatch_emit import staged_stall

    stopped: list = []
    survivors: list = []
    for record_path, record in staged_stall.fire_records_for_run(repo_root, run_id):
        if record.get("state") == "exited":
            continue
        result = stop_fire(Path(record_path), record, ps)
        stopped.extend(result["stopped"])
        survivors.extend(result["survivors"])
    return {"stopped": sorted(set(stopped)), "survivors": sorted(set(survivors))}
