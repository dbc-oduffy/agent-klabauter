"""Warm-server boot cost in process time: how much CPU a freshly spawned server (and its pool
workers) spends before it answers, and before its pool is ready.

Spawns the real `coordinator_core/warm/server.py` from a tmp engine root through
`client.spawn_detached` (the production spawn seam), then samples CPU time of the server process
and its pool children with psutil. Process time is the verdict; wall time is printed only as
context because it measures the load the box happens to carry.

Milestones, in order:
  listener   the breadcrumb names the server (election won, endpoint connectable, imports done).
  accept     a `warm.request_status` poll is answered: the accept process serves, no pool involved.
             `accept_answer_process_ms` is the tree CPU here.
  first      a `ping` op is answered: the guard-class path, which builds the dispatch pool and
             starts a worker. `server_process_ms_to_first_answer` is the SERVER process's own CPU
             here; `tree_process_ms_to_first_answer` adds the pool children.
  pool_ready the tree CPU has gone quiet (no growth over `SETTLE_WINDOW_SECS`) with pool workers
             alive: worker initializer and the emit-chain prewarm thread are done.
             `pool_ready_process_ms` is the tree CPU here.

Phase attribution is the tree-CPU delta between milestones: boot (interpreter, imports, election)
= spawn..listener; preload (op-registry import, context build) = listener..accept; pool build
(`_ensure_dispatch_pool`, worker start, worker initializer's registry preload) = accept..first;
settle (workers' threaded registry preload finishing) = first..pool_ready; workers no longer prewarm the emit chain.

`--handover` starts the server through `round.start_successor_pair_in_hold` on the copied root
(optionally over a booted old pair with `--old-pair`) and adds `handover` (True iff the successor
answered inside the one attempt's `NEW_PAIR_READY_BUDGET_SECS`) and `handover_wall_ms`.

`--boot-phases [--runs N]` attributes the server's own boot clock instead: the `server_boot`
telemetry row's `listener_secs` (spawn..endpoint bound) and `ready_secs` (spawn..answerable), each
split into named phases with wall and process time. The server is started through a trace entry
script written into the tmp engine root, which wraps each boot step in a timing stamp held in memory
and flushed once, after the server stamped `ready_secs`: the engine itself gains no boot-path write.
Output is one JSON object (`BOOT_PHASE_KEYS`) per run plus a `median` object.

Usage: python coordinator_core/benchmarks/warm_pair_boot_process_time.py [--work-dir DIR]
[--cold-pyc] [--handover [--old-pair]] [--assert-budget] [--boot-phases [--runs N]]. Exit 1 only
under --assert-budget when `server_process_ms_to_first_answer` exceeds `FIRST_ANSWER_BUDGET_MS`, or
with --handover when the successor did not answer first time; --boot-phases exits 1 when a run
produced no trace or telemetry row.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import shutil
import sys
import threading
import time
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Iterator, Optional

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from coordinator_core.benchmarks.isolated_clone import (
    _normalized,
    _process_is_rooted_under,
    mkdtemp_for_clone,
    rmtree_or_raise,
)
from coordinator_core.temp_layout import mkdtemp_in
from coordinator_core.warm import breadcrumb, client, skew
from coordinator_core.warm import telemetry
from coordinator_core.warm.telemetry import SPAWN_EPOCH_ENV
from coordinator_core.warm.starter_watch import starter_env

#: The brightline: a new warm server must reach its first answer within this much process time.
FIRST_ANSWER_BUDGET_MS = 500.0
SAMPLE_INTERVAL_SECS = 0.01
SETTLE_POLL_SECS = 0.25
#: Tree CPU growth below this over `SETTLE_WINDOW_SECS` reads as quiet.
SETTLE_QUIET_MS = 15.0
SETTLE_WINDOW_SECS = 0.5
#: A phase that never completes is a hang, reported as a missing milestone, never a number.
MILESTONE_TIMEOUT_SECS = 180.0
SETTLE_TIMEOUT_SECS = 120.0
_LISTENER_AUTOSTART_ENV = "COORDINATOR_WARM_LISTENER_AUTOSTART"
REQUEST_STATUS_METHOD = "warm.request_status"
PING_METHOD = "ping"

#: Boot never reads these; skipping them keeps the copy cheap. `__pycache__` is kept on purpose:
#: a live engine boots with warm bytecode, and a cold-pyc boot would measure the compiler.
_COPY_IGNORE = shutil.ignore_patterns("tests", "*.md")


@dataclass(frozen=True)
class CpuSnapshot:
    """Cumulative CPU of the server process and of its pool children at one instant."""

    wall_secs: float
    server_ms: float
    pool_ms: float
    pool_workers: int

    @property
    def tree_ms(self) -> float:
        return self.server_ms + self.pool_ms


@dataclass
class BootReport:
    server_process_ms_to_first_answer: Optional[float] = None
    tree_process_ms_to_first_answer: Optional[float] = None
    accept_answer_process_ms: Optional[float] = None
    pool_ready_process_ms: Optional[float] = None
    pool_workers_at_pool_ready: int = 0
    phase_process_ms: dict = field(default_factory=dict)
    wall_ms: dict = field(default_factory=dict)
    missing: list = field(default_factory=list)
    #: Handover mode only. `handover` is the single `start_successor_pair_in_hold` attempt's result:
    #: True iff the successor answered inside `handover_budget_ms` (so it answered on attempt 1).
    handover: Optional[bool] = None
    handover_wall_ms: Optional[int] = None
    handover_budget_ms: Optional[int] = None
    handover_message: str = ""

    def within_budget(self) -> bool:
        """Plain boot: first answer inside `FIRST_ANSWER_BUDGET_MS`. Handover: the successor
        answered on its one attempt (a cold-bytecode copy measures the compiler, not the 500ms bar)."""
        if self.handover is not None:
            return (
                self.handover
                and not self.missing
                and all(ms <= FIRST_ANSWER_BUDGET_MS for ms in self.phase_process_ms.values())
            )
        v = self.server_process_ms_to_first_answer
        return v is not None and v <= FIRST_ANSWER_BUDGET_MS


def _link_or_copy(src: str, dst: str) -> None:
    try:
        os.link(src, dst)
    except OSError:
        shutil.copy2(src, dst)


def build_engine_root(
    dest: Path, source_root: Path, *, cold_pyc: bool = False, fresh_copy: bool = False
) -> Path:
    """A stamped engine root under `dest` holding `source_root`'s `coordinator_core`.

    Files are hard-linked when the volume allows (copied otherwise); the server only reads them.
    `cold_pyc` leaves the bytecode behind: the state of a tree a publish copy just replaced.
    `fresh_copy` writes new files instead of links: a publish copy's files are new on disk, which a
    hard link to an already-read source is not.
    """
    ignore = shutil.ignore_patterns("tests", "*.md", "__pycache__") if cold_pyc else _COPY_IGNORE
    shutil.copytree(
        source_root / "coordinator_core",
        dest / "coordinator_core",
        ignore=ignore,
        copy_function=shutil.copy2 if fresh_copy else _link_or_copy,
    )
    # trap: the stamp may be a hard link to the source's own; writing in place would restamp the source engine.
    stamp = dest / "coordinator_core" / skew.ENGINE_STAMP_FILENAME
    stamp.unlink(missing_ok=True)
    stamp.write_text("sha:boot-process-time\n", encoding="utf-8", newline="\n")
    head = dest / "coordinator_core" / skew.ENGINE_SOURCE_HEAD_FILENAME
    head.unlink(missing_ok=True)
    head.write_text("sha:boot-process-time\n", encoding="utf-8", newline="\n")
    return dest


def snapshot(proc: Any, t0: float) -> CpuSnapshot:
    """Cumulative CPU of `proc` and its live descendants. A child that vanished mid-read counts 0."""
    import psutil

    def _cpu(p: Any) -> float:
        times = p.cpu_times()
        return (times.user + times.system) * 1000.0

    server_ms = _cpu(proc)
    pool_ms = 0.0
    workers = 0
    for child in proc.children(recursive=True):
        try:
            pool_ms += _cpu(child)
            workers += 1
        except psutil.Error:
            continue
    return CpuSnapshot(time.monotonic() - t0, server_ms, pool_ms, workers)


class Probe(threading.Thread):
    """One request/response over the server endpoint, off the sampler's thread."""

    def __init__(self, endpoint: str, method: str, token: str) -> None:
        super().__init__(daemon=True)
        self._endpoint = endpoint
        self._frame = (
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": method, "params": {}, "_engine_token": token})
            + "\n"
        ).encode("utf-8")
        self.done = threading.Event()
        self.response: Optional[dict] = None
        self.error: Optional[str] = None

    def run(self) -> None:
        try:
            fh = client._open_pipe(self._endpoint)
            try:
                fh.write(self._frame)
                fh.flush()
                line = fh.readline()
            finally:
                fh.close()
            self.response = json.loads(line) if line else None
            if self.response is None:
                self.error = "empty reply"
        except Exception as exc:  # noqa: BLE001 -- the report names the failure
            self.error = repr(exc)
        finally:
            self.done.set()


def _not_ready(response: Optional[dict]) -> bool:
    """True for the engine-skew reply a still-booting server gives every request: ask again."""
    return ((response or {}).get("error") or {}).get("code") == client.ENGINE_SKEW


def phase_deltas(marks: dict) -> dict:
    """Tree-CPU ms spent between consecutive milestones present in `marks`."""
    order = (
        ("boot_imports_election", None, "listener"),
        ("registry_preload_context", "listener", "accept"),
        ("pool_build_worker_init", "accept", "first"),
        ("emit_prewarm_settle", "first", "pool_ready"),
    )
    out: dict = {}
    for name, prev, cur in order:
        if cur not in marks or (prev is not None and prev not in marks):
            continue
        base = 0.0 if prev is None else marks[prev].tree_ms
        out[name] = round(marks[cur].tree_ms - base, 1)
    return out


def _wait_for_crumb(engine_root: Path, deadline: float) -> Optional[dict]:
    while time.monotonic() < deadline:
        crumb = breadcrumb.read_breadcrumb(engine_root)
        if crumb and isinstance(crumb.get("pid"), int) and crumb.get("pipe"):
            return crumb
        time.sleep(SAMPLE_INTERVAL_SECS)
    return None


def _answered(probe: Probe, proc: Any, t0: float, deadline: float) -> Optional[CpuSnapshot]:
    while not probe.done.wait(SAMPLE_INTERVAL_SECS):
        if time.monotonic() > deadline:
            return None
    snap = snapshot(proc, t0)
    return snap if probe.response is not None and "error" not in probe.response else None


def _settle(proc: Any, t0: float) -> Optional[CpuSnapshot]:
    deadline = time.monotonic() + SETTLE_TIMEOUT_SECS
    window_start = snapshot(proc, t0)
    window_began = time.monotonic()
    while time.monotonic() < deadline:
        time.sleep(SETTLE_POLL_SECS)
        now = snapshot(proc, t0)
        if abs(now.tree_ms - window_start.tree_ms) > SETTLE_QUIET_MS:
            window_start, window_began = now, time.monotonic()
        elif time.monotonic() - window_began >= SETTLE_WINDOW_SECS and now.pool_workers > 0:
            return now
    return None


def stop_engine_root(engine_root: Path) -> None:
    """End every pair process under `engine_root`: the production graceful stop first, a kill only
    for a survivor. Never raises."""
    import psutil

    from coordinator_core.warm import pair_stop

    _adopt_orphans(True)
    try:
        pair_stop.stop_warm_pair(engine_root)
    except Exception:  # noqa: BLE001 -- cleanup: fall through to the survivor kill
        pass
    for found in pair_stop.find_pair_processes(engine_root):
        try:
            kill_tree(psutil.Process(found.pid))
        except psutil.Error:
            pass
    # trap: a dead server's forkserver and pool workers name the root only by their cwd, and have no parent left
    root = _normalized(engine_root)
    for proc in psutil.process_iter():
        if proc.pid != os.getpid() and _process_is_rooted_under(proc, root):
            try:
                kill_tree(proc)
            except Exception:  # noqa: BLE001 -- the suite's kill tripwire refuses an orphan it cannot trace
                pass
    _adopt_orphans(False)


def _adopt_orphans(on: bool) -> None:
    """On Linux, make orphaned descendants children of this process, so they stay in its own tree."""
    if sys.platform != "linux":
        return
    import ctypes

    ctypes.CDLL(None).prctl(36, int(on), 0, 0, 0)  # PR_SET_CHILD_SUBREAPER


def kill_tree(proc: Any) -> None:
    import psutil

    try:
        victims = proc.children(recursive=True) + [proc]
    except psutil.Error:
        return
    for victim in victims:
        try:
            victim.kill()
        except psutil.Error:
            pass
    psutil.wait_procs(victims, timeout=10)


@contextmanager
def isolated_runtime(runtime_base: Path) -> Iterator[None]:
    """Point the warm runtime at `runtime_base` and keep the http listener from autostarting.

    Both are inherited by a server spawned inside the block, so the tmp engine root's pair never
    touches the box's runtime directory or leaves a foreign listener behind. The server ends with this process.
    """
    overrides = {breadcrumb.RUNTIME_BASE_ENV: str(runtime_base), _LISTENER_AUTOSTART_ENV: "0", **starter_env()}
    saved = {key: os.environ.get(key) for key in overrides}
    os.environ.update(overrides)
    try:
        yield
    finally:
        for key, value in saved.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value


@contextlib.contextmanager
def _short_runtime_base() -> Iterator[Path]:
    """A fresh runtime base, removed on exit. trap: the server's unix socket lives under it and `sun_path` caps
    at 100 bytes, which the managed temp root overruns."""
    base = mkdtemp_in("wpb-", None if sys.platform == "win32" else "/tmp")
    try:
        yield base
    finally:
        rmtree_or_raise(base, label="warm-pair-boot-runtime")


@contextlib.contextmanager
def _launched_from(engine_root: Path) -> Iterator[None]:
    """Detached spawns lead `PYTHONPATH` with the launching engine: make that `engine_root`, so the booted
    server imports the tmp tree and not this checkout."""
    from coordinator_core.ops.ceremony import detached_spawn

    saved = detached_spawn._ENGINE_ROOT
    detached_spawn._ENGINE_ROOT = str(engine_root)
    try:
        yield
    finally:
        detached_spawn._ENGINE_ROOT = saved


def measure(engine_root: Path, runtime_base: Path) -> BootReport:
    """Spawn the server under `engine_root` and report its boot cost in process time."""
    with isolated_runtime(runtime_base), _launched_from(engine_root):
        return _measure_in_runtime(engine_root, BootReport())


def _measure_in_runtime(engine_root: Path, report: BootReport) -> BootReport:
    import psutil

    proc = None
    try:
        token = skew.compute_client_token(engine_root)
        t0 = time.monotonic()
        spawned = client.spawn_detached(
            str(engine_root), client.SERVER_ENTRY_SCRIPT, env_extra={SPAWN_EPOCH_ENV: repr(time.time())}
        )
        if not spawned:
            report.missing.append("spawn")
            return report
        crumb = _wait_for_crumb(engine_root, time.monotonic() + MILESTONE_TIMEOUT_SECS)
        if crumb is None:
            report.missing.append("listener")
            return report
        proc = psutil.Process(crumb["pid"])
        _sample_milestones(proc, crumb["pipe"], token, t0, report)
        return report
    finally:
        if proc is not None:
            stop_engine_root(engine_root)


def _sample_milestones(proc: Any, pipe: str, token: str, t0: float, report: BootReport) -> None:
    """Walk listener/accept/first/pool_ready on the server `proc` and fill `report`."""
    marks = {"listener": snapshot(proc, t0)}

    deadline = time.monotonic() + MILESTONE_TIMEOUT_SECS
    while True:
        accept_probe = Probe(pipe, REQUEST_STATUS_METHOD, token)
        accept_probe.start()
        accept = _answered(accept_probe, proc, t0, deadline)
        if accept is not None or time.monotonic() > deadline:
            break
        if accept_probe.error is None and not _not_ready(accept_probe.response):
            break
        time.sleep(SAMPLE_INTERVAL_SECS)
    if accept is None:
        report.missing.append(f"accept ({accept_probe.error})")
    else:
        marks["accept"] = accept

    ping_probe = Probe(pipe, PING_METHOD, token)
    ping_probe.start()
    first = _answered(ping_probe, proc, t0, deadline)
    if first is None:
        report.missing.append(f"first ({ping_probe.error})")
    else:
        marks["first"] = first
        ready = _settle(proc, t0)
        if ready is None:
            report.missing.append("pool_ready")
        else:
            marks["pool_ready"] = ready

    if "accept" in marks:
        report.accept_answer_process_ms = round(marks["accept"].tree_ms, 1)
    if "first" in marks:
        report.server_process_ms_to_first_answer = round(marks["first"].server_ms, 1)
        report.tree_process_ms_to_first_answer = round(marks["first"].tree_ms, 1)
    if "pool_ready" in marks:
        report.pool_ready_process_ms = round(marks["pool_ready"].tree_ms, 1)
        report.pool_workers_at_pool_ready = marks["pool_ready"].pool_workers
    report.phase_process_ms = phase_deltas(marks)
    report.wall_ms = {k: round(v.wall_secs * 1000.0) for k, v in marks.items()}


def measure_handover(engine_root: Path, runtime_base: Path, *, old_pair: bool = False) -> BootReport:
    """Run the publish handover on `engine_root` and report the successor's boot cost.

    The successor is started by `round.start_successor_pair_in_hold` (one attempt, the production
    budget `NEW_PAIR_READY_BUDGET_SECS`) while the publish marker is held, as a klabauter publish
    does after its copy. With `old_pair` an old generation is booted first and the source head flipped to
    a new one, so the handover pins, spawns, waits and stops the old pair; without it the root has
    no pair and the successor is the only one. Phases are sampled on the successor's server process.
    """
    with isolated_runtime(runtime_base), _launched_from(engine_root):
        return _measure_handover_in_runtime(engine_root, BootReport(), old_pair)


def _boot_old_pair(engine_root: Path, deadline: float) -> Optional[dict]:
    token = skew.compute_client_token(engine_root)
    if not client.spawn_detached(
        str(engine_root), client.SERVER_ENTRY_SCRIPT, env_extra={SPAWN_EPOCH_ENV: repr(time.time())}
    ):
        return None
    crumb = _wait_for_crumb(engine_root, deadline)
    while crumb is not None and time.monotonic() < deadline:
        probe = Probe(crumb["pipe"], REQUEST_STATUS_METHOD, token)
        probe.start()
        answered = probe.done.wait(max(0.0, deadline - time.monotonic()))
        if answered and probe.response is not None and not _not_ready(probe.response):
            return crumb
        time.sleep(SAMPLE_INTERVAL_SECS)
        crumb = breadcrumb.read_breadcrumb(engine_root)
    return None


def _measure_handover_in_runtime(engine_root: Path, report: BootReport, old_pair: bool) -> BootReport:
    import io

    import psutil

    from coordinator_core.percolate import round as percolate_round

    proc = None
    try:
        old_pid: Optional[int] = None
        old_head: Optional[bytes] = None
        if old_pair:
            old_crumb = _boot_old_pair(engine_root, time.monotonic() + MILESTONE_TIMEOUT_SECS)
            if old_crumb is None:
                report.missing.append("old_pair")
                return report
            old_pid = old_crumb["pid"]
            old_head = skew.read_engine_source_head_bytes(engine_root)
            skew.replace_engine_source_head_bytes(engine_root, b"sha:boot-process-time-successor\n")
        token = skew.compute_client_token(engine_root)
        outcome: dict = {}
        err = io.StringIO()

        def _handover() -> None:
            began = time.monotonic()
            try:
                with breadcrumb.hold_publish_marker(engine_root, holder="warm-pair-boot-benchmark"):
                    outcome["ok"] = percolate_round.start_successor_pair_in_hold(
                        engine_root, err=err, old_source_head=old_head
                    )
            except Exception as exc:  # noqa: BLE001 -- the report names the failure
                outcome["ok"] = False
                err.write(repr(exc))
            outcome["wall_ms"] = round((time.monotonic() - began) * 1000.0)

        t0 = time.monotonic()
        runner = threading.Thread(target=_handover, daemon=True)
        runner.start()
        deadline = time.monotonic() + MILESTONE_TIMEOUT_SECS
        crumb = None
        while time.monotonic() < deadline and crumb is None:
            found = _wait_for_crumb(engine_root, time.monotonic() + SETTLE_POLL_SECS)
            if found is not None and found["pid"] != old_pid:
                crumb = found
        if crumb is None:
            report.missing.append("listener")
        else:
            proc = psutil.Process(crumb["pid"])
            try:
                _sample_milestones(proc, crumb["pipe"], token, t0, report)
            except psutil.Error as exc:
                report.missing.append(f"milestones ({exc!r})")
        runner.join(timeout=percolate_round.NEW_PAIR_READY_BUDGET_SECS + SETTLE_TIMEOUT_SECS)
        report.handover = bool(outcome.get("ok"))
        report.handover_wall_ms = outcome.get("wall_ms")
        report.handover_budget_ms = round(percolate_round.NEW_PAIR_READY_BUDGET_SECS * 1000.0)
        report.handover_message = err.getvalue().strip()
        return report
    finally:
        stop_engine_root(engine_root)


TRACE_ENTRY_NAME = "boot_phase_trace_entry.py"
# The same literal is read inside `_TRACE_ENTRY_SOURCE` (a plain string, not interpolated): change both together.
TRACE_FILE_ENV = "COORDINATOR_BOOT_PHASE_TRACE_FILE"
TRACE_TIMEOUT_SECS = 60.0
#: The keys every `--boot-phases` run object carries; a phase name is a key of `phases`.
BOOT_PHASE_KEYS = ("listener_secs", "ready_secs", "spawn_to_listener", "listener_to_ready", "top_phase", "missing")
#: Stamped by the trace entry but not a boot phase: it ends the window the telemetry row closes.
_NON_PHASE_STAMPS = frozenset({"record_own_boot"})

#: Runs as the server's script would: it wraps each named boot step of `warm/server.py` in a
#: (name, wall_start, wall_end, cpu_start, cpu_end) stamp kept in memory, runs the production
#: `_process_entry`, and writes the stamps once after `_record_own_boot` returned (that call
#: stamps `ready_secs` first). The `__main__` guard keeps a spawn-started pool worker, which
#: re-imports this file as `__mp_main__`, from booting a second server.
_TRACE_ENTRY_SOURCE = '''\
import json
import os
import sys
import time


def _main():
    entry = [time.time(), time.process_time()]
    stamps, seen, missing = [], set(), []

    def wrap(owner, attr, name):
        orig = getattr(owner, attr)

        def traced(*args, **kwargs):
            if name in seen:
                return orig(*args, **kwargs)
            seen.add(name)
            w0, c0 = time.time(), time.process_time()
            try:
                return orig(*args, **kwargs)
            finally:
                stamps.append([name, w0, time.time(), c0, time.process_time()])

        setattr(owner, attr, traced)

    from coordinator_core.warm import server

    imported = [time.time(), time.process_time(), len(sys.modules)]
    elect = "_elect_windows_pipe" if sys.platform == "win32" else "_elect_unix_socket_endpoint"
    steps = (
        ("scrub_test_env", "", "scrub_test_env"),
        ("raise_engine_priority", "", "_raise_engine_priority"),
        ("ladder_gone_check", "idle", "ladder_gone_tombstoned"),
        ("publish_marker_check", "breadcrumb", "publish_marker_blocks_boot"),
        ("compute_client_token", "skew", "compute_client_token"),
        ("election", "", elect),
        ("boot_version_state", "_BootVersionState", "__init__"),
        ("breadcrumb_write", "breadcrumb", "write_breadcrumb"),
        ("declare_execution_route", "", "_declare_execution_route"),
        ("scrub_test_harness_env", "", "_scrub_test_harness_env"),
        ("pin_cwd", "", "_pin_cwd"),
        ("register_stack_dump_signal", "", "_register_stack_dump_signal"),
        ("start_dump_request_poll", "", "_start_dump_request_poll"),
        ("suppress_pool_worker_consoles", "", "_suppress_pool_worker_consoles"),
        ("not_ready_answerer_start", "_NotReadyAnswerer", "start"),
    )
    for name, owner, attr in steps:
        try:
            wrap(getattr(server, owner) if owner else server, attr, name)
        except AttributeError:
            missing.append(name)

    def flush():
        path = os.environ["COORDINATOR_BOOT_PHASE_TRACE_FILE"]
        payload = {"pid": os.getpid(), "entry": entry, "imported": imported, "stamps": stamps,
                   "missing_steps": missing}
        with open(path + ".tmp", "w", encoding="utf-8") as fh:
            json.dump(payload, fh)
        os.replace(path + ".tmp", path)

    record = server._record_own_boot

    def record_then_flush(*args, **kwargs):
        try:
            return record(*args, **kwargs)
        finally:
            flush()

    server._record_own_boot = record_then_flush
    sys.exit(server._process_entry())


if __name__ == "__main__":
    _main()
'''


def _entry(wall_secs: float, cpu_secs: float) -> dict:
    return {"wall_ms": round(wall_secs * 1000.0, 1), "process_ms": round(cpu_secs * 1000.0, 1)}


def _window(phases: dict, total_secs: Optional[float], label: str) -> dict:
    spent = sum(p["wall_ms"] for p in phases.values())
    unattributed = None if total_secs is None else round(total_secs * 1000.0 - spent, 1)
    return {"phases": phases, "unattributed_wall_ms": unattributed, "unattributed_name": label}


def _top_phase(*windows: dict) -> Optional[str]:
    ranked = []
    for window in windows:
        ranked.extend((p["wall_ms"], name) for name, p in window["phases"].items())
        if window["unattributed_wall_ms"] is not None:
            ranked.append((window["unattributed_wall_ms"], window["unattributed_name"]))
    return max(ranked)[1] if ranked else None


def attribute_boot(trace: dict, row: Optional[dict], spawn_epoch: float) -> dict:
    """One boot's attribution: the telemetry `row`'s two clocks, each split into the trace's stamps.

    `spawn_to_listener` = interpreter start (spawn..trace entry), the server import, then every step
    stamped up to the election's end. `listener_to_ready` = every step stamped after it.
    `unattributed_wall_ms` is the window's clock minus its named phases (boot code between them, an
    import inside a step's caller, scheduler wait).
    """
    missing = list(trace.get("missing_steps", []))
    listener_secs = None if row is None else row.get("listener_secs")
    ready_secs = None if row is None else row.get("ready_secs")
    if row is None:
        missing.append("server_boot_row")
    entry_wall, entry_cpu = trace["entry"]
    imported_wall, imported_cpu, module_count = trace["imported"]
    stamps = sorted(
        (s for s in trace["stamps"] if s[0] not in _NON_PHASE_STAMPS), key=lambda s: s[1]
    )
    election = next((s for s in stamps if s[0] == "election"), None)
    if election is None:
        missing.append("election")
    first: dict = {
        "interpreter_startup": _entry(entry_wall - spawn_epoch, entry_cpu),
        "server_import": _entry(imported_wall - entry_wall, imported_cpu - entry_cpu),
    }
    second: dict = {}
    for name, w0, w1, c0, c1 in stamps:
        target = first if election is not None and w1 <= election[2] else second
        target[name] = _entry(w1 - w0, c1 - c0)
    to_listener = _window(first, listener_secs, "unattributed_spawn_to_listener")
    to_ready = _window(
        second,
        None if listener_secs is None or ready_secs is None else ready_secs - listener_secs,
        "unattributed_listener_to_ready",
    )
    return {
        "listener_secs": listener_secs,
        "ready_secs": ready_secs,
        "spawn_to_listener": to_listener,
        "listener_to_ready": to_ready,
        "top_phase": _top_phase(to_listener, to_ready),
        "imported_modules": module_count,
        "missing": missing,
    }


def median_attribution(runs: list) -> dict:
    """Per-key medians over the runs that produced both clocks; `runs_used` says how many."""
    import statistics

    usable = [r for r in runs if r.get("listener_secs") is not None and r.get("ready_secs") is not None]
    if not usable:
        return {"runs_used": 0, "missing": ["no run produced a server_boot row"]}

    def med(values: list) -> Optional[float]:
        values = [v for v in values if v is not None]
        return round(statistics.median(values), 3) if values else None

    out: dict = {
        "runs_used": len(usable),
        "listener_secs": med([r["listener_secs"] for r in usable]),
        "ready_secs": med([r["ready_secs"] for r in usable]),
        "missing": sorted({m for r in runs for m in r.get("missing", [])}),
    }
    for window_key in ("spawn_to_listener", "listener_to_ready"):
        names = []
        for r in usable:
            names.extend(n for n in r[window_key]["phases"] if n not in names)
        phases = {
            n: {
                field_: med([r[window_key]["phases"][n][field_] for r in usable if n in r[window_key]["phases"]])
                for field_ in ("wall_ms", "process_ms")
            }
            for n in names
        }
        out[window_key] = {
            "phases": phases,
            "unattributed_wall_ms": med([r[window_key]["unattributed_wall_ms"] for r in usable]),
            "unattributed_name": usable[0][window_key]["unattributed_name"],
        }
    out["top_phase"] = _top_phase(out["spawn_to_listener"], out["listener_to_ready"])
    return out


def _read_trace(path: Path) -> Optional[dict]:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _boot_with_trace(engine_root: Path, trace_path: Path) -> dict:
    """Start one traced server under `engine_root`, wait for its trace, stop it, attribute it."""
    import psutil

    pid: Optional[int] = None
    try:
        spawn_epoch = time.time()
        if not client.spawn_detached(
            str(engine_root),
            TRACE_ENTRY_NAME,
            env_extra={SPAWN_EPOCH_ENV: repr(spawn_epoch), TRACE_FILE_ENV: str(trace_path)},
        ):
            return {"missing": ["spawn"]}
        deadline = time.monotonic() + TRACE_TIMEOUT_SECS
        trace = _read_trace(trace_path)
        while trace is None and time.monotonic() < deadline:
            time.sleep(SAMPLE_INTERVAL_SECS)
            trace = _read_trace(trace_path)
        if trace is None:
            return {"missing": ["trace"]}
        pid = trace.get("pid")
        rows = [r for r in telemetry.server_boot_samples(engine_root) if r.get("pid") == pid]
        return attribute_boot(trace, rows[-1] if rows else None, spawn_epoch)
    finally:
        stop_engine_root(engine_root)
        if isinstance(pid, int):
            try:
                kill_tree(psutil.Process(pid))
            except psutil.Error:
                pass


def run_boot_phases(
    work_dir: Optional[Path] = None,
    source_root: Optional[Path] = None,
    *,
    cold_pyc: bool = False,
    runs: int = 1,
) -> list:
    """`runs` sequential traced boots of one tmp engine root built from `source_root`; one
    `attribute_boot` object per boot."""
    source = source_root if source_root is not None else Path(__file__).resolve().parents[2]
    tmp = mkdtemp_for_clone(source, prefix="wbp-")
    try:
        root = build_engine_root(tmp / "engine", source, cold_pyc=cold_pyc)
        (root / TRACE_ENTRY_NAME).write_text(_TRACE_ENTRY_SOURCE, encoding="utf-8", newline="\n")
        out = []
        with _short_runtime_base() as runtime, isolated_runtime(runtime), _launched_from(root):
            for index in range(runs):
                out.append(_boot_with_trace(root, tmp / f"trace-{index}.json"))
        return out
    finally:
        rmtree_or_raise(tmp, label="warm-pair-boot-phases")


def run(
    work_dir: Optional[Path] = None,
    source_root: Optional[Path] = None,
    *,
    cold_pyc: bool = False,
    handover: bool = False,
    old_pair: bool = False,
) -> BootReport:
    """Build a tmp engine root from `source_root` (default: this checkout) and measure one boot,
    or with `handover` the successor's boot under the publish handover over a freshly copied tree."""
    source = source_root if source_root is not None else Path(__file__).resolve().parents[2]
    tmp = mkdtemp_for_clone(source, prefix="wbt-")
    try:
        root = build_engine_root(tmp / "engine", source, cold_pyc=cold_pyc, fresh_copy=handover)
        with _short_runtime_base() as runtime:
            if handover:
                return measure_handover(root, runtime, old_pair=old_pair)
            return measure(root, runtime)
    finally:
        rmtree_or_raise(tmp, label="warm-pair-boot")


def main(argv: Optional[list] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--work-dir", type=Path, default=None)
    parser.add_argument("--cold-pyc", action="store_true", help="boot from a tree with no bytecode cache")
    parser.add_argument("--assert-budget", action="store_true")
    parser.add_argument(
        "--handover", action="store_true", help="start the successor through the publish handover"
    )
    parser.add_argument(
        "--old-pair", action="store_true", help="with --handover: boot an old pair first and swap it"
    )
    parser.add_argument(
        "--boot-phases", action="store_true", help="attribute listener_secs/ready_secs to named boot phases"
    )
    parser.add_argument("--runs", type=int, default=1, help="with --boot-phases: number of boots")
    args = parser.parse_args(argv)
    if args.old_pair and not args.handover:
        parser.error("--old-pair needs --handover")
    if args.boot_phases and (args.handover or args.assert_budget):
        parser.error("--boot-phases excludes --handover and --assert-budget")
    if args.runs != 1 and not args.boot_phases:
        parser.error("--runs needs --boot-phases")
    if args.runs < 1:
        parser.error("--runs must be at least 1")
    if args.boot_phases:
        results = run_boot_phases(args.work_dir, cold_pyc=args.cold_pyc, runs=args.runs)
        for result in results:
            print(json.dumps(result, sort_keys=True))
        median = median_attribution(results)
        print(f"listener_secs={median.get('listener_secs')} ready_secs={median.get('ready_secs')}")
        print("median=" + json.dumps(median, sort_keys=True))
        return 0 if median["runs_used"] == len(results) else 1
    report = run(args.work_dir, cold_pyc=args.cold_pyc, handover=args.handover, old_pair=args.old_pair)
    if args.handover:
        print(f"handover={report.handover}")
        print(f"handover_wall_ms={report.handover_wall_ms} budget_ms={report.handover_budget_ms}")
        print(f"phase_process_ms={json.dumps(report.phase_process_ms, sort_keys=True)}")
    print(f"server_process_ms_to_first_answer={report.server_process_ms_to_first_answer}")
    print(f"tree_process_ms_to_first_answer={report.tree_process_ms_to_first_answer}")
    print(f"pool_ready_process_ms={report.pool_ready_process_ms}")
    print(f"accept_answer_process_ms={report.accept_answer_process_ms}")
    print(json.dumps(asdict(report), sort_keys=True))
    if args.assert_budget and not report.within_budget():
        return 1
    return 0


if __name__ == "__main__":
    from coordinator_core.benchmarks import declare_benchmark_origin

    declare_benchmark_origin()
    sys.exit(main())
